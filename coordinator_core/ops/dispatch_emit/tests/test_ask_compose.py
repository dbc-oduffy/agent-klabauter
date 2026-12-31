"""compose_ask_script: phase order, size-phase presence, halts before execute, validator cleanliness."""

from __future__ import annotations

import json
import re
from unittest import mock

import pytest

from coordinator_core.ops._workflow_contract import Severity, run_checks
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_compose, prompt_fragments, stage_family
from coordinator_core.ops.dispatch_emit.ask_compose import AskComposeRefused, compose_ask_script
from coordinator_core.ops.dispatch_emit.prompt_fragments import resolve_fragment_refs
from coordinator_core.ops.dispatch_emit.rag_use import (
    HALT_PROJECT_RAG_CADENCE,
    HALT_PROJECT_RAG_NOT_SERVING,
    HALT_PROJECT_RAG_UNUSED,
)
from coordinator_core.ops.dispatch_emit.land_run_contract import WAKE_DIGEST_COMMIT_OP
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    ASK_PHASES,
    HALT_REFUSAL,
    OP_ASK_GATE,
    OP_ASK_STAGE,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, unshare_agent_head, unshare_regex_literals

pytestmark = pytest.mark.complete


_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_RUN_ID = "run-1"
# repo_root is the fake "REPO", so head_sha cannot supply the base the run-prep review needs.
_FAKE_BASE_SHA = "a" * 40


def _stub_wrap(text, **_wrap_kw):
    return _BLITZ_FN, ["Size", "Plan"]


def _compose(**over):
    kw = dict(
        repo_root="REPO",
        prompt="add a thing",
        sizing_rel=None,
        run_id=_RUN_ID,
        session_id=None,
        wrap_stage=_stub_wrap,
        plan_blitz_text="stub",
        run_base_sha=_FAKE_BASE_SHA,
        **REVIEW_KW,
    )
    kw.update(over)
    # Hoisting is off under this directory's fixtures, so the literal-text script exceeds the runner cap that
    # the hoisted production script is pinned to in test_ask_compose_raw_script_under_cap.
    with mock.patch.object(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9):
        return compose_ask_script(**kw)


_NO_FOLD = "if (!_stagedManifest) { _manifest = { error: 'no folded stage manifest"


def _titles(script):
    import re

    block = script.split("phases: [", 1)[1].split("]", 1)[0]
    return re.findall(r"'([^']*)'", block)


@pytest.mark.parametrize("home", ["docs/plans", "docs/plans/2026-11"])
def test_prior_work_block_names_the_prior_art_sidecar_beside_the_located_plan(tmp_path, home):
    from types import SimpleNamespace

    sizing = "state/sizings/2026-11-20-x.yaml"
    (tmp_path / home).mkdir(parents=True)
    (tmp_path / home / "2026-11-20-x.md").write_text("plan", encoding="utf-8")
    (tmp_path / home / "2026-11-20-x.prior-art-check.md").write_text("pa", encoding="utf-8")
    lookup = SimpleNamespace(exact=(), related=())
    block = ask_compose._prior_work_block(str(tmp_path), lookup, sizing)
    assert f"prior-art sidecar: {home}/2026-11-20-x.prior-art-check.md" in block


def test_phases_follow_the_contract_order_for_a_raw_ask():
    titles = _titles(_compose())
    present = [p for p in ASK_PHASES if p in titles]
    assert {"size", "accept", "plan"} <= set(present) and "stage" not in titles
    positions = [titles.index(p) for p in present]
    assert positions == sorted(positions)
    assert titles.index("plan") < titles.index("Execute") < titles.index("Review wave") < titles.index("Verify")
    assert "execute" not in titles and "review" not in titles


def test_raw_ask_has_a_size_phase_and_a_sized_one_does_not(tmp_path, monkeypatch):
    raw = _compose()
    assert "phase('size')" in raw and "size" in _titles(raw)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    sized = _compose(prompt=None, sizing_rel="state/sizings/x.yaml")
    assert "phase('size')" not in sized and "size" not in _titles(sized)
    assert "state/sizings/x.yaml" in sized


def test_a_relayed_compose_never_labels_the_ask_text_as_the_pms():
    script = _compose(prompt="RELAYED-MARK do it", ask_source="relayed")
    assert "Relayed ask (an agent" in script
    assert "\\n\\nAsk:\\n" not in script
    assert "relayed-ask.md" in script
    assert "the relayed ask (an EM" in script
    assert "every PM requirement for this run" not in script
    assert "\\n\\nAsk:\\n" in _compose(prompt="RELAYED-MARK do it")


def test_the_assemble_command_passes_the_relayed_ask_file_only_for_a_relayed_run():
    flag = f"--relayed-ask-file REPO/{RECORD_DIR_ROOT}/{_RUN_ID}/relayed-ask.md"
    assert flag in _compose(prompt="do it", ask_source="relayed")
    assert "--relayed-ask-file" not in _compose(prompt="do it")


def test_ask_source_is_refused_unless_pm_or_relayed_and_never_with_a_sizing(monkeypatch):
    with pytest.raises(AskComposeRefused):
        _compose(ask_source="em")
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    with pytest.raises(AskComposeRefused):
        _compose(prompt=None, sizing_rel="state/sizings/x.yaml", ask_source="relayed")


def test_exactly_one_of_prompt_or_sizing_is_required():
    with pytest.raises(AskComposeRefused):
        _compose(prompt=None, sizing_rel=None)
    with pytest.raises(AskComposeRefused):
        _compose(sizing_rel="state/sizings/x.yaml")


def test_each_halt_assigns_before_the_guarded_stage_and_execute():
    script = _compose()
    halt_at = script.index("_gate.halt || !_gate.arm")
    no_fold = script.index(_NO_FOLD)
    assert halt_at < no_fold < script.index("phase('Execute')")
    assert script.index("_halted = { halted:", halt_at) < no_fold
    stage_guard = script.rindex("if (!_halted) {", 0, no_fold)
    # Execute's guard may be compound (`!_halted && ...`), so match the prefix only.
    exec_guard = script.rindex("if (!_halted", 0, script.index("phase('Execute')"))
    assert halt_at < stage_guard < exec_guard
    assert "return { halted:" not in script[: script.index("phase('Execute')")]
    assert "_halted = { halted: 'no-op'," in script
    assert "..._gate.halt" in script
    assert f"'{HALT_REFUSAL}'" in script


def test_not_closeable_and_stop_rule_halts_carry_the_refire_next_action():
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

    script = _compose()
    assert hrc.is_mechanical("not_closeable") and hrc.is_irreversible("stop_rule")
    for kind in ("not_closeable", "stop_rule"):
        assert f"'{kind}'" in script
    assert "!_halted.next_action && _nextAction" in script
    assert "_halted.next_action = _nextAction;" in script


def test_script_carries_manifest_marker_and_both_verbs():
    script = _compose()
    assert f"\n{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{_RUN_ID}/manifest.json\n" in script
    assert RUN_DIR_ROOT not in script.split(ASK_MANIFEST_MARKER)[1].split("\n")[0]
    assert OP_ASK_GATE in script and OP_ASK_STAGE in script


def test_script_validates_with_zero_errors():
    findings = run_checks(_compose())
    assert [f for f in findings if f.severity is Severity.ERROR] == []


def test_no_fire_substring_and_no_clock_or_spawn_globals():
    script = _compose()
    assert "--fire" not in script
    assert "Date.now" not in script and "Math.random" not in script


def test_log_guard_precedes_every_log_call_in_the_script():
    script = _compose()
    guard = "if (typeof log === 'undefined') globalThis.log = () => {};"
    assert script.count(guard) == 1
    first_call = re.search(r"(?<![\w.])log\(", script)
    assert first_call is not None and script.index(guard) < first_call.start()


def test_review_wave_declares_paths_from_the_manifest():
    script = _compose()
    assert "_manifest.review_declared_paths" in script
    assert "phase('Review prep')" not in script and "label: 'review:coordinator:review-prep'" not in script
    assert script.index("phase('Execute')") < script.index("phase('Review wave')")
    assert script.count("review.prep") >= 1 and "\"slice_prefix\"" in script


def test_m_plus_stage_is_embedded_only_when_the_arm_can_be_m_plus(monkeypatch):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    assert "async function planBlitz(" not in _compose(prompt=None, sizing_rel="s.yaml")
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    assert "async function planBlitz(" in _compose(prompt=None, sizing_rel="s.yaml")
    assert "async function planBlitz(" in _compose()


def test_blitz_phases_merge_into_meta_after_plan(m_plus_known_arm):
    titles = _titles(_compose())
    assert titles.index("plan") < titles.index("Size") and "stage" not in titles


def test_wrapped_stage_without_the_entry_function_is_refused(m_plus_known_arm):
    with pytest.raises(AskComposeRefused):
        _compose(wrap_stage=lambda t: ("function other() {}", []))


def test_prompt_text_is_escaped_into_the_script():
    script = _compose(prompt="back`tick ${x} \\ 'q'")
    assert "\\\\ \\'q\\'" in script
    assert not any(f.severity is Severity.ERROR for f in run_checks(script))


def test_size_prompt_walks_the_agent_to_a_gate_passing_sizing():
    size_line = _scout_prompt(_compose())
    assert "`writes`" in size_line and "exit_criterion" in size_line
    for needle in ("sizing-assemble", "--exit-criterion", "--write", "--no-plan-hand-off"):
        assert needle in size_line, needle


def test_size_agent_must_return_a_footprint():
    # The C9 live run's size agent returned writes [] for an ask naming its
    # one file, and the XS gate refused; the schema now requires it.
    from coordinator_core.ops.dispatch_emit import ask_compose

    assert "writes" in ask_compose._SCOUT_SCHEMA["required"]


def test_return_carries_the_plan_routes_terminal_commit_next_action():
    script = _compose(script_path="scratch/warp/ask.workflow.mjs", session_id="d7b9dc1a-1455-43e8-922f-87e734b5634e")
    ret = script[script.index("  const _terminalParams = () => ("):]
    assert "_closeable ? { kind: (" in ret
    assert f"? null : '{WAKE_DIGEST_COMMIT_OP}'), params: _terminalParams() }}" in ret
    assert "next_action: _nextAction" in ret[ret.rindex("  return { arm:"):]
    assert 'script_path: "scratch/warp/ask.workflow.mjs"' in ret
    assert 'session_id: "d7b9dc1a-1455-43e8-922f-87e734b5634e"' in ret
    assert f"integration_stem: '{_RUN_ID}.review-wave-bookkeeping'" in ret
    assert "plan_id: (_manifest.plan_id ?? null)" in ret
    for field in ("wave_sidecar_paths:", "prep:", "delivery:", "incomplete_chunks:"):
        assert field in ret, field


def test_size_phase_schema_and_prompt_require_gated_rows():
    script = _expand_body_blocks(_compose())
    size_stage = script.split("const _scoutedRaw = _keptScout ?? await", 1)[1].split("_writes = _scouted", 1)[0]
    assert '"gated"' in size_stage and '"owner_repo"' in size_stage
    assert "`gated`" in size_stage


def test_degraded_host_ask_review_stages_keep_their_narrow_types_and_every_stage():
    import re

    def types(script):
        return set(re.findall(r"agentType:\s*['\"]coordinator:([^'\"]+)", script))

    review_types = {"code-reviewer", "integrator"}
    normal = _compose()
    degraded = _compose(agent_type_host="host")
    assert review_types <= types(normal)
    assert review_types <= types(degraded)
    assert "general-purpose" not in degraded
    assert _titles(degraded) == _titles(normal)


_JUDGE_FRAGMENT = {
    **REVIEW_KW["review_roster_fragment"],
    "execute_review": {
        "stages": [
            *REVIEW_KW["review_roster_fragment"]["execute_review"]["stages"],
            {
                "kind": "judge",
                "agents": [
                    {"agentType": "coordinator:criterion-judge", "model": "opus", "effort": "low", "schema": "judge"}
                ],
            },
        ]
    },
}
_JUDGE_KW = {
    "review_roster_fragment": _JUDGE_FRAGMENT,
    "review_stage_schemas": {**REVIEW_KW["review_stage_schemas"], "judge": {"type": "object"}},
}


def test_a_roster_judge_runs_inside_the_one_verify_agent_and_feeds_the_criterion_digest():
    script = _compose(**_JUDGE_KW)
    assert "agentType: 'coordinator:criterion-judge'" not in script
    assert script.count("label: 'verify'") == 1
    opts = script[script.index("label: 'verify'") :].split("schema:", 1)[0]
    assert "phase: 'Verify'" in opts and "agentType: 'coordinator:executor'" in opts
    assert "Verify" in _titles(script)
    assert not {"Criterion judge", "Scoped test run", "docs", "ledger-check"} & set(_titles(script))
    assert "let _falsifierResult = null;" in script
    assert "(_planRel ?? _sizingRel)" in script
    assert "PLAN_PATH_SLOT_X" not in script
    assert "_falsifierResult = (_verify && _verify.judge) ? " in script
    assert "unjudged: verify leg returned no verdict" in script
    assert "_falsifierResult.differs_from_baseline" in script


def test_the_verify_agent_runs_on_the_xs_arm_where_the_scoped_test_does_not():
    script = _compose(**_JUDGE_KW)
    assert (
        "const _testOwed = () => (((_gate.arm !== 'xs' && !_xsTail) || _reviewApplied > 0 || "
        f"{ask_compose.XS_TEST_TARGET_JS}) && (_manifest.test_targets ?? []).length);"
    ) in script
    assert "_testWanted = !!_testOwed();" in script
    assert "if (_testWanted && _verify && _verify.test) { _testResult = _verify.test; }" in script
    assert "_falsifierResult = (_verify && _verify.judge)" in script


def test_the_verdict_follows_the_verify_agents_own_scoped_test_run():
    """C5: the criterion is ruled on a tree the tests have already run against. The order lives
    inside the one agent's prompt, and the re-run for a review fix is the same `_testWanted` guard."""
    script = _compose(**_JUDGE_KW)
    assert "_reviewApplied = _waveList().reduce(" in script
    assert script.index("const _reviewApplied") < script.index("_testWanted = !!_testOwed()") < script.index("_verify = await _vAsk()")
    assert script.index("(1) TESTS.") < script.index("(2) DOCS.") < script.index("(3) VERDICT.")
    assert "Run the scoped test targets: [" in script and "_manifest.test_targets" in script
    assert "_testLeg" not in script and "await _testLeg" not in script
    assert script.count("_testResult = _verify.test") == 2 and "_testResult = await agent(" not in script
    assert script.count("_verify = await _runVerify();") == 4
    flat = ask_compose._LEDGER_ITEMS_RULES.replace("\n", " ")
    assert "set tests_ran_at to that run's finish time (ISO-8601 UTC)" in flat
    assert "an earlier run, or an existing test not re-run, is not evidence and the item is 'not_met'" in flat
    assert ask_compose.TESTS_RAN_AT_KEY == "tests_ran_at"
    assert ask_compose._LEDGER_CHECK_SCHEMA["properties"]["items"]["items"]["properties"]["tests_ran_at"] == ask_compose._STR


def test_a_merged_leg_that_returns_no_test_leaves_the_result_unread_and_no_target_stays_degraded():
    script = _compose(**_JUDGE_KW)
    degraded = "{ status: 'degraded', summary: 'No terminal test run: ' + _manifest.no_test_target.reason }"
    assert degraded in script
    assert script.index("label: 'verify'") < script.index(degraded)


def test_the_review_phase_runs_on_every_arm_but_xs_and_xs_hands_commit_an_empty_wave():
    script = _compose()
    gate = "if (!_halted && !_reviewReused && !_noReviewPaths && ((_gate.arm !== 'xs' && !_xsTail) || _codeReviewOwed)) {\n"
    assert script.count(gate) == 1
    opened = script.index(gate)
    assert script.index("\n  phase(", opened) == script.index("\n  phase('Review wave');", opened)
    assert "phase('review')" not in script
    assert script.index("await Promise.all(_verifications);") < script.index(gate) < script.index("label: 'verify'")
    assert "if (!_halted && !_codeReviewOwed && (_gate.arm === 'xs' || _xsTail)) { _reviewWave = []; }" in script
    assert script.index(gate) < script.index("_reviewWave = [];") < script.index("  _nextAction = _closeable")
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def test_a_roster_without_a_judge_leaves_the_criterion_unrun():
    script = _compose()
    assert "_falsifierResult" not in script
    assert "Criterion judge" not in _titles(script)
    assert "label: 'verify'" in script and "`judge`" not in script


def test_the_judge_script_validates_with_zero_errors():
    findings = run_checks(_compose(**_JUDGE_KW))
    assert [f for f in findings if f.severity is Severity.ERROR] == []


def test_a_script_that_calls_cap_defines_it():
    script = _compose()
    assert "_cap(" in script
    assert "function _cap(" in script


@pytest.mark.parametrize("arm", ["xs", "s"])
def test_a_sized_ask_carries_the_preamble_into_every_row_executor_prompt(monkeypatch, arm):
    """An S-arm executor never saw the box terms "no UBT, do not verify by building"
    because --preamble was recorded on the receipt and dropped from the script."""
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml",
                      preamble="BOX TERMS: no UBT, do not verify by building.")

    execute = script.split("phase('Execute');", 1)[1]
    assert "BOX TERMS: no UBT, do not verify by building." in execute
    assert not [i for i in run_checks(script) if i.severity == Severity.ERROR]


@pytest.mark.parametrize("arm", ["xs", "s"])
def test_row_executor_prompt_carries_the_skill_weight_headroom_marker(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml")

    execute = script.split("phase('Execute');", 1)[1]
    assert _carries_marker(script, execute)
    assert ask_compose.SKILL_WEIGHT_MARKER in ask_compose.SKILL_WEIGHT_HEADROOM_CLAUSE
    assert not [i for i in run_checks(script) if i.severity == Severity.ERROR]


def _carries_marker(script, span):
    """True when `span` holds the marker inline or references an interned `_PFn` constant that does."""
    if ask_compose.SKILL_WEIGHT_MARKER in span:
        return True
    consts = re.findall(r"const (_(?:PF|BB)\d+) = ['`][^\n]*" + ask_compose.SKILL_WEIGHT_MARKER, script)
    return any(re.search(r"\b" + c + r"\b", span) for c in consts)


def _span(script, start, end):
    _, _, rest = script.partition(start)
    return rest.split(end, 1)[0] if end else rest


@pytest.mark.parametrize("arm", ["xs", "s"])
def test_skill_weight_marker_reaches_execute_review_and_fix_prompts(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml")

    spans = {
        "execute": _span(script, "phase('Execute');", "phase('Review wave');"),
        "codereview": _span(script, "phase('Review wave');", "phase('Review integration');"),
        "fix": _span(script, "Ledger-resume remaining-work leg", "label: 'ledger-remaining'"),
    }
    if arm == "xs":
        # The XS lane dispatches no fix leg: its legs are refused by name, so no fix prompt is composed.
        del spans["fix"]
    for name, span in spans.items():
        assert span.strip(), name
        assert _carries_marker(script, span), name


def test_review_prompt_carries_the_cross_repo_caller_clause(monkeypatch):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml")
    review = _span(script, "phase('Review wave');", "phase('Review integration');")
    assert "search the sibling repos for callers" in review or "search the sibling repos for callers" in script


def test_the_reviewer_brief_carries_the_skill_weight_marker(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import falsifier_integrity_phase as fip
    from coordinator_core.ops.dispatch_emit.ask_stage_plan import _reviewer_brief

    rubric = tmp_path / "rubric.md"
    rubric.write_text("rubric\n", encoding="utf-8")
    monkeypatch.setattr(fip, "_reviewer_rubric_path", lambda: rubric)
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "inst.py").write_text("print('ok')\n", encoding="utf-8", newline="\n")
    rel = "docs/plans/2026-10-02-reviewed.md"
    (tmp_path / rel).write_text(
        "---\ntitle: R\nprime_exit_criterion:\n  statement: s\n  falsifier:\n    how: run tools/inst.py\n"
        "    baseline_output: green\n    baseline_ref: abc1234\n    expected_when_true: red\n---\n# R\n",
        encoding="utf-8", newline="\n",
    )
    brief = _reviewer_brief(tmp_path, tmp_path / "run", "S1", {"falsifier_review_of": rel, "writes": []})
    assert ask_compose.SKILL_WEIGHT_MARKER in brief


@pytest.mark.parametrize("arm", ["m_plus", "roadmap", None])
def test_a_preamble_the_arm_cannot_deliver_is_refused_not_recorded(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    kw = {"prompt": None, "sizing_rel": "s.yaml"} if arm else {}

    with pytest.raises(AskComposeRefused, match="--preamble"):
        _compose(preamble="BOX TERMS", **kw)


@pytest.mark.parametrize("over", [{}, {"prompt": None, "sizing_rel": "state/sizings/x.yaml"}])
def test_every_digest_var_read_is_declared(over):
    import re

    from coordinator_core.ops.dispatch_emit.wake_digest import (
        CHUNK_REASON_VAR,
        PLAN_HELD_VAR,
        RUNTIME_VARS,
    )

    script = _compose(**over)
    for name in (*RUNTIME_VARS, PLAN_HELD_VAR, CHUNK_REASON_VAR):
        if re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", script):
            assert re.search(rf"\b(const|let) {re.escape(name)}\b", script), name


def test_s_plan_author_is_handed_the_scaffold_launcher_not_a_skill():
    script = _compose()
    assert "/bin/coordinator-doc-new" in script and "--sizing-object" in script
    assert "through the plan skill" not in script


def test_doe_typed_calls_take_their_model_from_the_table(tmp_path):
    from coordinator_core.ops.dispatch_emit import emit

    for name in ("_COMMIT_MODEL", "_DOCS_MODEL"):
        assert not hasattr(ask_compose, name)
    script = _compose()
    commit = ask_compose._agent(
        "'p'", label="commit", phase="commit", agent_type=ask_compose._COMMIT_AGENT_TYPE, schema={},
    )
    assert f"model: '{emit._AGENT_MODELS[emit._COMMIT_AGENT_TYPE]}'" in commit
    scout = script.split("label: 'size'", 1)[1].split("schema:", 1)[0]
    assert f"model: '{emit._AGENT_MODELS['coordinator:sizing-scout']}'" in scout
    accept = script.split("label: 'accept'", 1)[1].split("schema:", 1)[0]
    assert f"model: '{emit._AGENT_MODELS['coordinator:apm']}'" in accept
    verify = script.split("label: 'verify'", 1)[1].split("schema:", 1)[0]
    assert f"model: '{emit._AGENT_MODELS[emit._EXECUTOR_AGENT_TYPE]}'" in verify


def test_an_override_changing_a_pinned_type_model_is_refused():
    from coordinator_core.ops.dispatch_emit import emit

    with pytest.raises(emit.MalformedAgentOverrideError):
        ask_compose._agent(
            "'p'", label="commit", phase="commit", agent_type=emit._COMMIT_AGENT_TYPE,
            schema={}, agent_model="sonnet",
        )
    with pytest.raises(emit.MalformedAgentOverrideError):
        emit.resolve_agent_model("coordinator:sizing-scout", "opus")


def test_stage_is_folded_into_the_plan_agent_s_last_act():
    plan_prompt = _agent_prompt(_compose(), "plan")
    assert OP_ASK_STAGE in plan_prompt and "as `stage_reply`" in plan_prompt


_BB_DECL = re.compile(r"^const (_BB\d+) = `((?:[^`\\]|\\.)*)`;\n", re.M | re.S)


def _expand_body_blocks(script):
    """The script with each shared `_BBn` template const dropped and its text spelled in place of every reference, so a prompt slice reads what the agent receives."""
    decls = {
        name: "'" + re.sub(r"\\(.)|'", lambda m: (m.group(1) if m.group(1) in ("`", "$") else m.group(0)) if m.group(1) else "\\'", text) + "'"
        for name, text in _BB_DECL.findall(script)
    }
    body = _BB_DECL.sub("", script)
    for name in sorted(decls, key=lambda n: -int(n[3:])):
        body = re.sub(rf"\b{name}\b", lambda _m, t=decls[name]: t, body)
    return prompt_fragments.fold_literals(body) if decls else body


def _scout_prompt(script):
    return next(ln for ln in _expand_body_blocks(script).splitlines() if "const _scouted" in ln)


def _gate_prompt(script):
    """The gate act's call text: the gate is an engine op call in the script, with no gate agent whose prompt could carry a stage or falsifier act."""
    script = _expand_body_blocks(script)
    assert "label: 'gate'" not in script
    return next(ln for ln in script.splitlines() if "let _gate = _gateUnwrap(" in ln)


def _presized(monkeypatch, arm="xs", **over):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    return _compose(prompt=None, sizing_rel="state/sizings/x.yaml", **over)


def test_the_scout_runs_ask_stage_as_its_last_act_for_xs_only():
    scout = _scout_prompt(_compose())
    after_stage = scout.split(OP_ASK_STAGE, 1)[1].split('"properties"', 1)[0]
    base, edge = after_stage.split(", except that with a resume_plan in the gate reply", 1)
    assert OP_ASK_STAGE in scout and "plan_path" not in base and "`plan_path` to it" in edge
    assert scout.index(OP_ASK_GATE) < scout.index(OP_ASK_STAGE)
    assert scout.rindex(OP_ASK_STAGE) > scout.index("sizing-assemble")
    assert "stage_reply" in ask_compose._ASK_SCOUT_STAGED_SCHEMA["properties"]


def test_the_presized_gate_agent_stages_inside_the_one_gate_op(monkeypatch):
    script = _presized(monkeypatch)
    gate = _gate_prompt(script)
    assert "_gateHostRun()" in gate and OP_ASK_STAGE not in gate
    host_run = next(ln for ln in script.splitlines() if "const _gateHostRun = " in ln)
    assert "engineOp('gate.host_run'" in host_run and "stage_act: true, gated: _gated" in host_run


def test_the_gate_reply_schemas_carry_the_stage_reply(monkeypatch):
    assert "stage_reply" in ask_compose._GATE_STAGED_SCHEMA["properties"]
    assert "stage_reply" in ask_compose._ASK_SCOUT_STAGED_SCHEMA["properties"]
    assert "stage_error" not in ask_compose._GATE_STAGED_SCHEMA["properties"]


def test_a_gate_stage_error_halts_by_name_not_as_a_missing_manifest(monkeypatch):
    script = _presized(monkeypatch)
    assert "{ await _adoptStageReply(_gate.stage_reply); }" in script
    assert "stage_error" not in script


def test_a_stop_after_script_carries_no_stage_or_falsifier_act(monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN

    scout = _scout_prompt(_compose(stop_after=STOP_AFTER_PLAN, **_JUDGE_KW))
    assert OP_ASK_STAGE not in scout and "baseline falsifier" not in scout
    assert OP_ASK_STAGE not in _gate_prompt(_presized(monkeypatch, stop_after=STOP_AFTER_PLAN))


def test_folded_manifest_is_adopted_behind_the_rows_guard_and_the_fallback_stays():
    script = _compose()
    assert "{ await _adoptStageReply(_scouted.stage_reply); }" in script
    assert "_scoutClean" in script.split("_adoptStageReply(_scouted.stage_reply)", 1)[0].splitlines()[-1]
    assert "phase('stage')" not in script and "label: 'stage'" not in script
    assert "if (_stagedManifest) { _manifest = _stagedManifest; }" in script
    assert _NO_FOLD in script


def test_a_staging_path_with_no_folded_manifest_halts_naming_the_missing_fold():
    script = _compose()
    assert OP_ASK_STAGE in _scout_prompt(script)
    tail = script.split(_NO_FOLD, 1)[1]
    assert "_manifest.error || (!(_manifest.rows ?? []).length" in tail.split("phase('Execute')", 1)[0]
    assert "no folded stage manifest" in script


def test_a_sized_in_run_non_xs_scout_authors_the_falsifier_behind_the_adopted_spec_guard():
    script = _compose(**_JUDGE_KW)
    scout = _scout_prompt(script)
    assert "baseline falsifier" in scout and "never your premise evidence" in scout
    assert "falsifier" in ask_compose.ASK_SCOUT_SCHEMA["properties"]
    assert "_asLegFalsifier(_scouted.falsifier, 'sizing-scout')" in script
    assert "_falsifierSpec = _scoutFalsifier ?? _legFalsifier;" in script
    assert script.index("_scoutClean") < script.index("_scoutFalsifier")
    assert "_falsifierSpec.authored_by" in script


def test_a_roster_without_a_judge_folds_no_falsifier_act():
    assert "baseline falsifier" not in _scout_prompt(_compose())


def test_a_presized_script_has_a_falsifier_leg_author_the_falsifier(monkeypatch):
    script = _presized(monkeypatch, arm="s", **_JUDGE_KW)
    assert "_scoutFalsifier" not in script and "baseline falsifier" not in _gate_prompt(script)
    assert "_falsifierSpec = _legFalsifier;" in script
    assert ", 'exit-criterion-falsifier'); } catch" in script
    leg = _agent_prompt(script, "falsifier")
    assert "coordinator:exit-criterion-falsifier" in script and "dispatch.record_falsifier" in leg
    assert "author the baseline falsifier" not in _agent_prompt(script, "plan")


def test_the_raw_path_falsifier_leg_runs_only_when_the_scout_returned_none():
    script = _compose(**_JUDGE_KW)
    assert "&& !(_scoutFalsifier ?? _legFalsifier)) {" in script
    assert "author the baseline falsifier" not in _agent_prompt(script, "plan")


def _agent_prompt(script, label):
    script = _expand_body_blocks(script)
    end = script.index(f"label: '{label}'")
    return script[script.rindex("agent(", 0, end) : end]


@pytest.mark.parametrize("presized", [False, True])
@pytest.mark.parametrize("arm", ["xs", "s", "m_plus"])
def test_the_falsifier_leg_is_composed_once_and_guarded_to_the_arms_above_xs(monkeypatch, arm, presized):
    script = _presized(monkeypatch, arm=arm, **_JUDGE_KW) if presized else _compose(**_JUDGE_KW)
    if presized and arm == "xs" and "label: 'falsifier'" not in script:
        return  # the minimal XS script; a presized XS owing a footprint leg composes the guarded full one
    assert script.count("label: 'falsifier'") == 1
    assert "(_gate.arm === 's' || _gate.arm === 'm_plus')" in script
    assert script.index("label: 'falsifier'") < script.index("phase('plan');", script.index("label: 'falsifier'"))


def test_the_m_plus_spine_review_copies_the_recorded_falsifier_on_both_paths(monkeypatch):
    scripts = [s for s in (_compose(**_JUDGE_KW), _presized(monkeypatch, arm="m_plus", **_JUDGE_KW)) if "label: 'plan-review'" in s]
    assert scripts, "no composed script carries a plan-review leg; the spine-review falsifier copy is unguarded"
    for script in scripts:
        review = _agent_prompt(script, "plan-review")
        assert "author the baseline falsifier" not in review and "three values verbatim" in review


def test_every_readiness_running_leg_reads_the_reply_whole(monkeypatch):
    scripts = [_compose(**_JUDGE_KW), _presized(monkeypatch, arm="m_plus", **_JUDGE_KW)]
    seen = 0
    for script in scripts:
        for label in ("plan-review", "plan-revise", "plan-patch"):
            if f"label: '{label}'" in script:
                seen += 1
                assert ask_compose._WHOLE_REPLY_SENTENCE in _agent_prompt(script, label)
    assert seen, "no composed script carries a readiness-running leg"


def test_folded_scripts_validate_with_zero_errors(monkeypatch):
    for script in (_compose(**_JUDGE_KW), _presized(monkeypatch, **_JUDGE_KW)):
        assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def _ratio_kw(*extra_agents):
    stages = [dict(s) for s in REVIEW_KW["review_roster_fragment"]["execute_review"]["stages"]]
    wave = next(s for s in stages if s["kind"] == "review-wave")
    wave["agents"] = [
        {
            "agentType": "coordinator:code-reviewer",
            "model": "sonnet",
            "effort": "low",
            "per": "slice",
            "schema": "wave",
            "executor_rows_per_reviewer": {"min": 3, "max": 4},
        },
        *extra_agents,
    ]
    return {
        "review_roster_fragment": {
            **REVIEW_KW["review_roster_fragment"],
            "execute_review": {"stages": stages},
        },
        "review_stage_schemas": REVIEW_KW["review_stage_schemas"],
        "run_base_sha": _FAKE_BASE_SHA,
    }


_KIRA = {
    "agentType": "coordinator:overengineering-reviewer",
    "model": "opus",
    "effort": "low",
    "per": "whole-diff",
    "schema": "wave",
    "min_tshirt": "L",
}


def test_the_ask_wave_sizes_reviewers_from_the_manifest_rows_and_gates_kira_on_the_gate_tshirt():
    script = _compose(**_ratio_kw(_KIRA))
    wave = script.split("phase('Review wave')", 1)[1] if "phase('Review wave')" in script else script
    assert "(_manifest?.rows ?? []).length" in wave
    assert "_gate?.tshirt" in wave
    kira_line = next(l for l in script.split("\n") if "coordinator:overengineering-reviewer" in l)
    assert '((_gate?.tshirt) == null || ["L", "XL", "XXL"].includes(_gate?.tshirt)) ?' in kira_line
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def test_the_ask_script_predeclares_wave_not_run_as_an_empty_list():
    script = _compose(**_ratio_kw())
    assert script.count("let _waveNotRun = [];") == 1
    assert "const _waveNotRun" not in script
    assert "wave_not_run: (Array.isArray(_waveNotRun) ? _waveNotRun : [])" in script


def test_the_sizing_write_asks_for_json_and_the_ledger_check_schema_carries_met_by():
    script = _compose(**_ratio_kw())
    assert "--json" in script
    assert "met_by" in script


def test_the_ledger_charter_measures_size_requirements_on_lf_normalized_blobs_not_the_working_copy():
    for relayed in (True, False):
        charter = ask_compose._folded_ledger_charter(
            relayed=relayed, ledger_rel="l.md", record_dir="r", run_dir="d", in_run_commit=False
        )
        assert ask_compose._LEDGER_SIZE_RULE in charter
        assert charter.index(ask_compose._LEDGER_SIZE_RULE) < charter.index("HEAD-measured gate")


def test_the_ask_script_return_carries_a_research_halts_fire_list():
    script = _compose(**_ratio_kw())
    assert "_halted.halted === 'research' && Array.isArray(_halted.fire) ? _halted.fire" in script


def test_a_roster_without_a_delivery_verifier_assigns_the_not_rostered_reason():
    script = _compose(**_ratio_kw())
    assert "_deliveryNotRun = 'roster names no coordinator:delivery-verifier';" in script
    assert "_deliveryVerdict = null;" in script
    assert "const _deliveryNotRun" not in script
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def _reword_prompt(script):
    return next(ln for ln in _expand_body_blocks(script).splitlines() if "label: 'size-reword'" in ln)


def test_size_reword_runs_assemble_gate_and_stage_itself_with_no_wrapper_agent():
    script = _compose()
    assert "label: 'assemble-reword'" not in script and "label: 'gate-reword'" not in script
    reword = _reword_prompt(script)
    assert "<your reworded exit_criterion>" in reword
    assert OP_ASK_GATE in reword and OP_ASK_STAGE in reword
    for field in ("exit_code", "stdout", "arm", "halt", "stage_reply"):
        assert field in ask_compose._REWORD_SCHEMA["properties"]
    assert "_rewordStaged = !_scouted.halt && !!_scouted.arm;" in script
    assert "(_scoutClean || _rewordStaged)" in script
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def test_a_scout_reply_without_exit_code_is_redispatched_once_then_halts_distinctly():
    script = _compose()
    assert script.count("label: 'size-retry'") == 1
    assert "you did not run sizing-assemble" in script
    assert script.index("label: 'size-retry'") < script.index("if (!_scoutAssembled) { _halted")
    assert "(_assembleProven(_scoutedFirst) || _execRefused(_scoutedFirst) || _scoutRefused(_scoutedFirst) || _scoutNeedsContext(_scoutedFirst) || _execHalt) ? _scoutedFirst : { ..._scoutedFirst, ...(_noShellCall(_scoutedFirst) ? { exec_status: undefined } : {}), ..._unr(await " in script
    assert "_scoutHasValues(_scoutedFirst) ? (" in script
    assert script.index("const _assembleProven") < script.index("label: 'size-retry'")
    assert "if (!_scoutAssembled) { _halted" in script
    assert ask_compose.SCOUT_DID_NOT_ASSEMBLE_REASON in script.replace("\\'", "'")
    assert "else if (_scouted.exit_code !== 0) { _halted" in script
    assert "sizing-assemble failed (exit " in script
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


@pytest.mark.spawns_process
def test_a_null_scout_result_is_unproven_not_a_throw():
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose()
    decls = [
        line.strip()
        for line in script.splitlines()
        if line.strip().startswith(("const _execRan = ", "const _blankFailure = ", "const _assembleProven = ", "const _scoutHasValues = ", "const _slugOf = "))
    ]
    assert len(decls) == 5
    prog = (
        "const _parseDecision = () => null; " + " ".join(decls)
        + " console.log(JSON.stringify([_assembleProven(null), _scoutHasValues(null), _assembleProven({exit_code: 1}),"
        " _assembleProven({exit_code: 1, stderr: 'boom'}), _slugOf(null), _slugOf(undefined)]));"
    )
    out = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(out.stdout) == [False, False, False, True, "ask", "ask"]


def test_a_paraphrased_scout_stdout_with_the_sizing_file_on_disk_does_not_halt():
    script = _compose()
    assert "label: 'sizing-probe'" not in script
    scout = _scout_prompt(script)
    assert "test -f" in scout and "sizing_present" in scout
    assert scout.index("sizing-assemble") < scout.index("test -f")
    assert "sizing_present" in ask_compose._ASK_SCOUT_STAGED_SCHEMA["properties"]
    assert "sizing_present" in ask_compose._ASK_SCOUT_SCHEMA["properties"]
    # The scout's own `test -f` answers only when assemble is unproven, and the halt fires only when the file is absent too.
    assert "const _sizingOnDisk = _assembleUnproven ? _scouted.sizing_present === true" in script
    assert "if (_assembleUnproven && !_sizingOnDisk) { _halted" in script
    assert script.index("const _assembleUnproven") < script.index("const _sizingOnDisk") < script.index("scout failure: sizing-assemble did not run")
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def test_size_reword_stage_fold_drops_with_stop_after():
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN

    assert OP_ASK_STAGE not in _reword_prompt(_compose(stop_after=STOP_AFTER_PLAN))


_RESUMED_WAVE = [
    {"slice_id": "s1", "verdict": "CLEAN", "findings": 0, "applied": 0},
    {"slice_id": "s2", "verdict": "BLOCKED", "findings": 3, "applied": 1},
]


def _eval_emitted_review_wave(fragment, *, rows, phase_verdicts):
    """Run a fragment cut from the composed review wave under node with the gate's resume verdicts.

    Fragments are cut from the emitted script by marker text, so reword a marker and its slice here together."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    prog = (
        f"const _reviewReused = false; const n = 2; const _manifest = {{ rows: {json.dumps(rows)} }}; "
        f"const _phaseVerdict = (k) => ({json.dumps(phase_verdicts)})[k] ?? null; "
        f"{ask_compose._RESUME_SLICE_IDS_DECL_JS.strip()} "
        f"const _gate = null; {ask_compose._RESUME_REVIEW_PATHS_DECL_JS.strip()} "
        f"console.log(JSON.stringify({fragment}));"
    )
    out = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_resumed_review_wave_sizes_and_briefs_itself_for_only_the_blocked_slice():
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_resume_review_blocked_slices import (
        _compose as _compose_grouped,
    )

    script = _compose_grouped()
    start = script.index("phase('Review wave');")
    count = script[script.index("const n = ", start) + len("const n = "):script.index("; return Array.from({ length: n }", start)]
    suffix_start = script.index("group_count: ' + n + ", start) + len("group_count: ' + n + ")
    suffix = script[suffix_start:script.index(" + ((_SCH + ", suffix_start)]
    rows = list(range(12))
    resumed = {"review": {"wave": _RESUMED_WAVE}}
    assert _eval_emitted_review_wave(count, rows=rows, phase_verdicts=resumed) == 1
    prompt = _eval_emitted_review_wave(suffix, rows=rows, phase_verdicts=resumed)
    assert 'review_slice_ids: ["s2"]' in prompt and "Review only the listed slice ids" in prompt
    assert _eval_emitted_review_wave(count, rows=rows, phase_verdicts={}) == 3
    assert _eval_emitted_review_wave(suffix, rows=rows, phase_verdicts={}) == ""


def test_a_stale_resume_plan_is_not_trusted_as_ready_and_a_decent_one_is(monkeypatch, m_plus_known_arm):
    monkeypatch.setattr(ask_compose, "stale_resume_plan", lambda root, sizing: "docs/plans/p.md")
    stale = _compose()
    monkeypatch.setattr(ask_compose, "stale_resume_plan", lambda root, sizing: None)
    decent = _compose()
    assert 'const _staleResumePlan = "docs/plans/p.md";' in stale
    assert "const _staleResumePlan = null;" in decent
    guard = "&& _gate.resume_plan !== _staleResumePlan) { _planRel = _gate.resume_plan; }"
    assert guard in stale and guard in decent


def test_chain_emit_prompt_declares_session_chat_no_veto():
    from coordinator_core.ops.dispatch_emit.fan_launcher import EMIT_RELAY_AUTHORITY

    script = "\n".join(ask_compose._chain_emit_start_lines(sizing_js="SZ", head="H", anchor="A", run_id="r1"))
    script = script.replace("\\'", "'")
    assert EMIT_RELAY_AUTHORITY in script
    assert script.index(EMIT_RELAY_AUTHORITY) < script.index("dispatch.emit")


def _js_literal_keys(js: str) -> set[str]:
    return set(re.findall(r"(\w+):", js))


@pytest.mark.parametrize("research", [False, True])
def test_composed_chain_emit_params_carry_only_accepted_dispatch_emit_keys(research):
    from coordinator_core.ops.dispatch_emit.op import _unknown_param_refusal

    keys = _js_literal_keys(ask_compose._chain_emit_params_js("SZ", research=research))
    assert keys >= {"session_id", "target_root"}
    assert _unknown_param_refusal({k: True for k in keys}) is None
    assert _unknown_param_refusal({**{k: True for k in keys}, "path": "x"}) is not None


def test_m_plus_chain_retries_a_bad_gate_emit_reply_once_with_composed_params():
    script = ask_compose._m_plus_chain_js(repo_root="R", head="H", anchor="A", run_id="r1")
    first = script.index("(_gate.chain_emit ??")
    retry = script.index("if (_why !== null) {")
    halt = script.index("did not start (")
    assert first < retry < halt
    assert script.count("_chainCheck(_ce);") == 2
    retry_leg = script[retry:halt]
    composed = ask_compose._chain_emit_params_js("_sizingRel")
    decl = script.index("const _emitAgent = async () =>")
    assert decl < first
    assert script.count("const _emitAgent = async") == 1
    assert script.count(f"JSON.stringify({composed})") == 1
    assert script.index(f"JSON.stringify({composed})") > decl
    assert "dispatch.emit" in script[decl:first]
    assert "await _emitAgent()" in retry_leg
    assert script.count("label: 'chain-emit'") <= 1


def test_self_run_chain_emit_has_no_second_attempt():
    script = "\n".join(ask_compose._chain_emit_start_lines(sizing_js="SZ", head="H", anchor="A", run_id="r1"))
    assert "if (_why !== null) {" not in script


def test_hoist_baseline_clears_declares_once_after_the_manifest_marker():
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
    from coordinator_core.ops.dispatch_emit.wake_digest import _BASELINE_CLEARS_JS

    script = f"head\n{ASK_MANIFEST_MARKER}m.json\n  a({_BASELINE_CLEARS_JS});\n  b({_BASELINE_CLEARS_JS});\n"
    out = ask_compose._hoist_baseline_clears(script)
    assert out.count(_BASELINE_CLEARS_JS) == 1
    assert out.index(f"const _baselineClears = {_BASELINE_CLEARS_JS};") > out.index(ASK_MANIFEST_MARKER)
    assert "a(_baselineClears);" in out and "b(_baselineClears);" in out
    single = f"{ASK_MANIFEST_MARKER}m.json\n  a({_BASELINE_CLEARS_JS});\n"
    assert ask_compose._hoist_baseline_clears(single) == single


def _run_chain_check(repo_root, reply):
    """Evaluate the composed `_chainCheck` under node against `reply`; returns (_chainPath, _why)."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    lines = ask_compose._chain_emit_start_lines(sizing_js="S", head="H", anchor="A", run_id="r1")
    start = lines.index("    const _chainCheck = (_ce) => {")
    check = "\n".join(lines[start:start + lines[start:].index("    };") + 1])
    prog = (
        f"const REPO_ROOT = {json.dumps(repo_root)}; const _runId = 'parent'; let _why = null; let _chainPath = null; let _chainRunId = '';\n"
        f"{check}\n_chainCheck({json.dumps(reply)});\nconsole.log(JSON.stringify([_chainPath, _why]));"
    )
    out = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


_WIN_ROOT = "Z:\\proj"  # abs-path-ok: fake root fixture
_W = "Z:/proj"  # abs-path-ok: fake root fixture
_Wl = "z:/proj"  # abs-path-ok: fake root fixture
_POSIX_ROOT = "/home/u/proj"


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "root,path,expected",
    [
        (_WIN_ROOT, f"{_W}/scratch/warp/r1/s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "scratch/warp/r1/s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "./scratch/warp/r1/s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "scratch\\warp\\r1\\s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "Z:\\proj\\scratch\\warp\\r1\\s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "Z:\\\\proj\\\\scratch\\\\warp\\\\r1\\\\s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "Z:/proj//scratch//warp/r1/s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT + "\\", "z:/proj/scratch/warp/r1/s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        ("z:/proj/", "Z:\\proj\\scratch\\warp\\r1\\s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        ("Z:\\proj\\\\", "z:\\proj\\scratch\\warp\\r1\\s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, _Wl.replace("/", "\\") + "\\scratch\\warp\\r1\\s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_WIN_ROOT, "/z/proj/scratch/warp/r1/s.workflow.mjs", f"{_Wl}/scratch/warp/r1/s.workflow.mjs"),
        (_POSIX_ROOT, "/home/u/proj/scratch/warp/r1/s.workflow.mjs", "/home/u/proj/scratch/warp/r1/s.workflow.mjs"),
        (_POSIX_ROOT, "scratch/warp/r1/s.workflow.mjs", "/home/u/proj/scratch/warp/r1/s.workflow.mjs"),
    ],
)
def test_chain_check_resolves_relative_and_differently_formed_emit_paths(root, path, expected):
    assert _run_chain_check(root, {"path": path, "run_id": "r1"}) == [expected, None]


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "root,path",
    [
        (_WIN_ROOT, "scratch/warp/../../evil.mjs"),
        (_WIN_ROOT, "../scratch/warp/r1/s.mjs"),
        (_WIN_ROOT, "Z://proj//scratch//warp//..//x.mjs"),  # abs-path-ok: fake root fixture
        (_POSIX_ROOT, "/home/u/proj/scratch/warp/../x.mjs"),
        (_POSIX_ROOT, "state/warp/../r1"),
    ],
)
def test_chain_check_still_refuses_parent_segment_paths(root, path):
    chain_path, why = _run_chain_check(root, {"path": path, "run_id": "r1"})
    assert chain_path is None
    assert why.startswith("emit path is not under ")


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "root,path,expected_root",
    [
        (_POSIX_ROOT, "state/warp/r1", _POSIX_ROOT),
        (_POSIX_ROOT, "/home/u/proj/state/warp/r1", _POSIX_ROOT),
        (_POSIX_ROOT, "/etc/scratch/warp/r1/s.mjs", _POSIX_ROOT),
        (_POSIX_ROOT, "scratch/warp/r1", _POSIX_ROOT),
        (_POSIX_ROOT, "", _POSIX_ROOT),
        (_WIN_ROOT, "state\\warp\\r1", _Wl),
        (_WIN_ROOT, f"{_W}/state/warp/r1/", _Wl),
    ],
)
def test_chain_check_uses_the_run_ids_own_script_for_a_non_script_path(root, path, expected_root):
    assert _run_chain_check(root, {"path": path, "run_id": "r1"}) == [
        f"{expected_root}/scratch/warp/r1.workflow.mjs",
        None,
    ]


@pytest.mark.spawns_process
@pytest.mark.parametrize("run_id", ["parent", "Parent", "", "../x", "a/b", "r1.staged-plan"])
def test_chain_check_refuses_a_non_script_path_without_a_usable_run_id(run_id):
    chain_path, why = _run_chain_check(_POSIX_ROOT, {"path": "state/warp/r1", "run_id": run_id})
    assert chain_path is None
    assert why.startswith("emit path is not under ")


@pytest.mark.spawns_process
def test_chain_check_refuses_an_errored_reply_with_a_record_directory():
    reply = {"path": "state/warp/r1", "run_id": "r1", "error": "denied"}
    assert _run_chain_check(_POSIX_ROOT, reply) == [None, "emit failed: denied"]


def test_chain_start_throw_abandons_the_minted_child_run():
    lines = ask_compose._chain_emit_start_lines(sizing_js="S", head="H", anchor="A", run_id="r1")
    body = "\n".join(lines)
    catch_at = body.index("_why = 'start threw: '")
    stage_loop_at = body.index("stage_pending", catch_at)
    window = body[catch_at:stage_loop_at]
    assert "abandon_run" in window
    guard_at = window.index("if (_chainRunId !== '')")
    assert guard_at < window.index("abandon_run")
    assert window.index("_why = 'start threw: '") < guard_at
    assert "catch (_ae) {}" in window
    assert "_why =" not in window[guard_at:window.index("\n      }")]
    assert "_chainRunId = _cid" in body[:catch_at]
    assert "_chainRunId = ''" in body[:catch_at]


def test_rag_first_line_reaches_the_stage_head_and_row_prompt_only_when_served(monkeypatch):
    marker = "RAG-FIRST-LINE-SENTINEL"
    monkeypatch.setattr(ask_compose._emit, "_example_retrieval_repo_brief_line", lambda root: marker)
    assert marker in _compose()
    monkeypatch.setattr(ask_compose._emit, "_example_retrieval_repo_brief_line", lambda root: None)
    assert marker not in _compose()


def test_blitz_baton_id_falls_back_to_the_sizing_stem_and_refuses_when_neither(m_plus_known_arm):
    script = _compose()
    lines = [ln for ln in script.splitlines() if "batons: [{" in ln]
    assert lines
    for ln in lines:
        assert "id: _gate.baton?.id ?? ((_sizingRel ?? '').split('/').pop().replace(/\\.yaml$/, '')" in ln
        assert "throw new Error('plan-blitz baton has no id: the gate returned none and no sizing stem')" in ln


@pytest.mark.spawns_process
def test_blitz_baton_id_expression_evaluates_to_stem_and_throws_when_empty(m_plus_known_arm):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    line = next(ln for ln in _compose().splitlines() if "batons: [{" in ln)
    start = line.index("id: _gate.baton?.id") + len("id: ")
    expr = line[start:line.index(", title:", start)]

    def _eval(gate, sizing_rel):
        prog = (
            f"const _gate = {json.dumps(gate)}; const _sizingRel = {json.dumps(sizing_rel)};\n"
            f"try {{ console.log(JSON.stringify(['ok', {expr}])); }} "
            "catch (e) { console.log(JSON.stringify(['threw', e.message])); }"
        )
        out = subprocess.run(
            [node, "-e", prog], capture_output=True, text=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return json.loads(out.stdout)

    assert _eval({"baton": {"id": "gate-id"}}, "a/b/stem-1.yaml") == ["ok", "gate-id"]
    assert _eval({}, "a/b/stem-1.yaml") == ["ok", "stem-1"]
    status, msg = _eval({}, "")
    assert status == "threw" and "baton has no id" in msg
    status, _ = _eval({}, None)
    assert status == "threw"


def test_preblitz_scan_past_its_cap_parks_with_a_not_started_reply(monkeypatch):
    import time

    monkeypatch.setattr(ask_compose, "PREBLITZ_STEP_SECS", 0.05)
    monkeypatch.setattr(ask_compose, "_preblitz_anchor_lines", lambda *_a: time.sleep(1.0) or [])
    with pytest.raises(ask_compose.PreblitzStepParked) as parked:
        ask_compose.preblitz_anchor_lines("/repo", "docs/plans/p.md")
    reply = parked.value.reply
    assert reply["status"] == "not-started" and reply["parked"] is True
    assert reply["step"] == ask_compose.PREBLITZ_STEP


def test_preblitz_scan_inside_its_cap_returns_its_lines(monkeypatch):
    monkeypatch.setattr(ask_compose, "_preblitz_anchor_lines", lambda *_a: ["CONTRADICTED: x -- y"])
    assert ask_compose.preblitz_anchor_lines("/repo", "docs/plans/p.md") == ["CONTRADICTED: x -- y"]
    assert ask_compose.preblitz_anchor_lines("/repo", None) == []


_ROOT = "/repo/root"


def _shared_root_script(*lines: str) -> str:
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER

    return "\n".join(["// head", ASK_MANIFEST_MARKER + "m.json", *lines, ""])


def test_share_repo_root_cuts_quoted_literals_to_one_const_and_wraps_member_access(monkeypatch):
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    script = _shared_root_script(
        f"const a = 'cd {_ROOT}/x'.trim();",
        f"const b = '{_ROOT}/y';",
        f"const c = 'in {_ROOT}/z ' + '{_ROOT}/w';",
        f"const t = `{_ROOT}/tpl`;",
        f"const w = 'run {_ROOT}/p --write ' + x;",
    )
    out = ask_compose._share_repo_root(script, (_ROOT,))
    const = next(ln for ln in out.splitlines() if ln.startswith(f"const {ask_compose._ROOT_FN}"))
    assert const.endswith(f"= '{_ROOT}';")
    assert "const a = ('cd ' + " + ask_compose._ROOT_FN in out and ").trim();" in out
    assert out.index(const) < out.index("const a")
    assert f"`{_ROOT}/tpl`" in out
    assert f"'run {_ROOT}/p --write '" in out
    assert out.count(_ROOT) == 3


def test_share_repo_root_leaves_a_root_used_under_the_threshold_alone(monkeypatch):
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    script = _shared_root_script(f"const a = '{_ROOT}/a';", f"const b = '{_ROOT}/b';")
    assert ask_compose._share_repo_root(script, (_ROOT,)) == script


def _precedence_script(uses: int) -> str:
    literal = ask_compose._lit(ask_compose._emit._BRIEF_PRECEDENCE_CLAUSE)
    body = "".join(f"const p{i} = {literal} + x;\n" for i in range(uses))
    return f"{body}{ASK_MANIFEST_MARKER}{{}}\n"


def test_share_brief_precedence_shares_tail_for_repeated_clause():
    clause = ask_compose._lit(ask_compose._emit._BRIEF_PRECEDENCE_CLAUSE)[1:-1]
    out = ask_compose._share_brief_precedence(_precedence_script(3))
    head, tail = clause[: ask_compose._PRECEDENCE_HEAD_LEN], clause[ask_compose._PRECEDENCE_HEAD_LEN :].replace("`", "\\`")
    assert out.count(f"const {ask_compose._PRECEDENCE_TAIL_FN} = `{tail}`;") == 1
    assert out.count(head + "' + " + ask_compose._PRECEDENCE_TAIL_FN) == 3
    assert out.count(tail) == 1
    assert out.index(f"const {ask_compose._PRECEDENCE_TAIL_FN}") < out.index(ASK_MANIFEST_MARKER)


def test_share_brief_precedence_leaves_single_use_untouched():
    script = _precedence_script(1)
    assert ask_compose._share_brief_precedence(script) == script


def _family_js() -> str:
    return ask_compose._family_run_js("'w:'", "'Execute'", "start-cmd ")


def test_family_result_schema_names_vendor_model_nullable_and_optional():
    js = _family_js()
    schema = json.loads(re.search(r"_FAMILY_RESULT_SCHEMA = (\{.*\});", js).group(1))
    assert schema["properties"][stage_family.VENDOR_MODEL_KEY] == {"type": ["string", "null"]}
    assert stage_family.VENDOR_MODEL_KEY not in schema["required"]
    assert schema["required"] == [*stage_family._RESULT_KEYS, stage_family.FAMILY_AUTHORED_KEY]


def test_family_attempt_normalizes_vendor_model_to_string_or_null_and_fallback_keeps_r_model():
    js = _family_js()
    norm = js.index("const _vm = typeof _fam.vendor_model === 'string'")
    assert js.index("if (!_fam) _fam = {") < norm < js.index("_fam.verdict === 'BLOCKED'")
    assert "vendor_model: _vm || null" in js
    fb = re.search(r"const _fb = \{[^}]*\}", js).group(0)
    assert "model: r.model" in fb and "vendor_model" not in fb
    assert "_fam.model" not in js


_BASE_REL = "docs/plans/2026-10-29-fixture.md"
_BASE_SIZING = "state/sizings/2026-10-29-baseref.yaml"


def _refire_world(tmp_path, *, marked):
    """A repo whose base commit holds `needle` in a.py; the worktree (HEAD) already dropped it, as a refire's does."""
    import subprocess

    def git(*args):
        return git_setup.run(
            ["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t", *args],
            check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    sha = git("rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("gone\n", encoding="utf-8")
    (tmp_path / _BASE_REL).write_text(
        "---\ntitle: fixture\nauthor: fixture\nstatus: draft\ncreated: 2026-10-29\n"
        f"sizing_object: {_BASE_SIZING}\n"
        "anchor_premises:\n  - id: AP1\n    claim: a.py holds the needle\n    check:\n"
        "      command: grep -c -F needle a.py\n      expect: '1'\n---\n\n# Fixture\n",
        encoding="utf-8",
    )
    if marked:
        run_dir = tmp_path / RECORD_DIR_ROOT / "ask-20261029T000000-abc123"
        run_dir.mkdir(parents=True)
        (run_dir / "base_ref.json").write_text(json.dumps({"base_ref": sha}), encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps({"sizing_rel": _BASE_SIZING}), encoding="utf-8")
    return sha


@pytest.mark.spawns_process
def test_preblitz_scan_reads_the_run_base_on_a_refire(tmp_path):
    _refire_world(tmp_path, marked=True)
    assert ask_compose.preblitz_anchor_lines(str(tmp_path), _BASE_REL) == []


@pytest.mark.spawns_process
def test_preblitz_scan_with_no_run_marker_reads_head_not_the_tree(tmp_path):
    _refire_world(tmp_path, marked=False)
    assert ask_compose.preblitz_anchor_lines(str(tmp_path), _BASE_REL) == []


@pytest.mark.spawns_process
def test_preblitz_scan_with_no_run_marker_does_not_count_uncommitted_dirt_as_landed(tmp_path):
    _refire_world(tmp_path, marked=False)
    (tmp_path / "a.py").write_text("other\n", encoding="utf-8")
    import subprocess

    commit = git_setup.run(
        ["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "drop"],
        capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert commit.returncode == 0
    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    assert ask_compose.preblitz_anchor_lines(str(tmp_path), _BASE_REL) == []
    from coordinator_core.ops import _anchor_premise
    from coordinator_core.ops.dispatch_emit.ask_contract import UNCOMMITTED_NOT_LANDED, premise_ref
    from coordinator_core.ops.plan_readiness_verdict import _plan_inputs

    text = (tmp_path / _BASE_REL).read_text(encoding="utf-8")
    fm = _plan_inputs(text)[6]
    anchors, _ = _anchor_premise.parse_anchors(fm, tmp_path)
    verdicts = _anchor_premise.anchor_verdicts(anchors, [], [], text, tmp_path, premise_ref(tmp_path, fm.get("sizing_object")))
    assert verdicts[0]["verdict"] == "UNRESOLVED" and UNCOMMITTED_NOT_LANDED in verdicts[0]["observed"]


@pytest.mark.spawns_process
def test_em_brief_block_reads_the_run_base_on_a_refire(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_stage import em_brief_block

    sha = _refire_world(tmp_path, marked=True)
    (tmp_path / "a.py").unlink()
    sizing = {"em_analysis": {"em_brief": "the fix lives in a.py"}}
    assert "CONTRADICTED" in em_brief_block(sizing, tmp_path)
    assert "CONTRADICTED" not in em_brief_block(sizing, tmp_path, sha)


def test_ledger_verdict_relay_carries_the_evidence_and_the_departure_reason(monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text

    literal_script_text(monkeypatch)
    script = _compose(in_run_commit=True)
    assert '"evidence","departure_reason"]' in script
    assert ".filter((k) => i[k]).map((k) => [k, i[k]])" in script


def _rag_gate_run(stage, reply):
    """Run the emitted per-stage rag gate under node over a stubbed `engineOp` reply; the resulting `_halted`."""
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("needs node to evaluate the composed stage gate")
    harness = (
        "(async () => {\n  let _halted = null; const _runId = 'r1', _SESSION_ID = 's', _sizingRel = 'z.yaml'; const log = () => {};\n"
        f"  const engineOp = async (op, p) => {{ if (op !== 'dispatch.stage_rag_gate' || p.stage !== {json.dumps(stage)}) throw new Error(op); return {reply}; }};\n"
        + ask_compose._STAGE_RAG_GATE_DECL_JS
        + "\n"
        + ask_compose._stage_rag_gate_js(stage)
        + "\n  console.log(JSON.stringify(_halted));\n})();"
    )
    proc = subprocess.run(
        ["node", "-e", harness], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def test_the_composed_script_gates_sizing_plan_build_and_review_in_order():
    script = _compose()
    assert script.count("dispatch.stage_rag_gate") == 1
    calls = [(m.group(1), m.start()) for m in re.finditer(r"await _ragGate\('(\w+)'\)", script)]
    assert [s for s, _ in calls] == ["sizing", "plan", "build", "review"]
    sizing, plan, build, review = [at for _, at in calls]
    assert sizing < script.index("phase('gate')") < script.index("label: 'plan'") < plan
    assert plan < script.index("let _stageHalt")
    assert build < script.index("const _reviewPaths") < review


@pytest.mark.parametrize("stage", ["sizing", "plan", "build", "review"])
@pytest.mark.parametrize(
    "halted_by",
    [
        "{ halted: " + repr(HALT_PROJECT_RAG_UNUSED) + ", agents: [{ agent_id: 'a1', agent_type: 'coordinator:sizing-scout', label: 'size', rag_calls: 0 }] }",
        "{ halted: " + repr(HALT_PROJECT_RAG_CADENCE) + ", agents: [{ agent_id: 'a2', agent_type: 'coordinator:code-reviewer', label: 'cr', rag_calls: 1 }] }",
        "{ halted: " + repr(HALT_PROJECT_RAG_NOT_SERVING) + ", layer: 'example-retrieval-repo', queries: [], agents: [] }",
        "{ halted: 'ue_corpus_gap', layer: 'ue-addon', queries: ['q'], agents: [] }",
    ],
)
def test_a_stage_gate_halts_on_the_replys_halted_by_and_carries_the_context(stage, halted_by):
    reply = "{ verdict: 'ok', tier: 'ue', rag_calls: 3, per_worker: [], halted_by: %s }" % halted_by
    halted = _rag_gate_run(stage, reply)
    kind = re.match(r"\{ halted: '(\w+)'", halted_by).group(1)
    assert halted["halted"] == kind and halted["run_id"] == "r1" and halted["sizing"] == "z.yaml"
    assert halted["rag_use"]["tier"] == "ue" and "halted_by" not in halted["rag_use"]
    assert stage in halted["next_action"] and halted["reason"].startswith(stage)
    assert isinstance(halted["agents"], list)
    if kind in (HALT_PROJECT_RAG_UNUSED, HALT_PROJECT_RAG_CADENCE):
        assert halted["agents"][0]["agent_id"] in ("a1", "a2")
    else:
        assert halted["layer"] and "queries" in halted


@pytest.mark.parametrize("verdict", ["ok", "degraded", "transcript_unreadable", "not_applicable", "rag_not_used"])
def test_a_stage_gate_without_halted_by_never_halts(verdict):
    assert _rag_gate_run("sizing", "{ verdict: '%s', rag_calls: 2, per_worker: [] }" % verdict) is None
    assert _rag_gate_run("plan", "null") is None


def test_a_composed_script_declares_a_helper_only_when_a_call_site_survives(monkeypatch):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: ask_compose.ARM_M_PLUS)
    monkeypatch.setattr(ask_compose, "_intake_sizing", lambda *_: None)
    called = unshare_regex_literals(_compose(prompt=None, sizing_rel="state/sizings/s.yaml"))
    assert "_adoptReadyError(_rd)" in called and "_takeReady(_ready)" in called and ask_compose._ADOPT_READY_ERROR_JS in called
    bare = unshare_regex_literals(_compose(prompt="do a thing", sizing_rel=None))
    for name, decl in (("_adoptReadyError", ask_compose._ADOPT_READY_ERROR_JS), ("_commitLedgerDetail", ask_compose.COMMIT_LEDGER_DETAIL_JS)):
        assert (decl in bare) == (bare.count(name) > 1), name


def test_drop_uncalled_helpers_keeps_a_called_declaration_and_drops_an_uncalled_one():
    decl = ask_compose._ADOPT_READY_ERROR_JS
    assert ask_compose._drop_uncalled_helpers("A\n" + decl + "\nB") == "A\n\nB"
    kept = "A\n" + decl + "\n_adoptReadyError(_ready);\nB"
    assert ask_compose._drop_uncalled_helpers(kept) == kept


def test_drop_unreferenced_decls_drops_an_unreferenced_one_and_keeps_a_referenced_one():
    drop = ask_compose._drop_unreferenced_decls
    block = "  function _gone(a) {\n    return _inner(a);\n  }"
    assert drop("A\n  const _x = [];\n  const _inner = () => 1;\nB") == "A\nB"
    assert drop("A\n" + block + "\n  const _inner = () => 1;\nB") == "A\nB"
    kept = "A\n  const _x = [];\n  _x.push(1);\n" + block + "\n  _gone(2);\n  const _inner = 3;\nB"
    assert drop(kept) == kept
    multi = "A\n  const _a = 1, _b = 2;\nB"
    assert drop(multi) == multi
    ledger = "A\n  const _LEDGER_PREFIX = 'x';\nB"
    assert drop(ledger) == ledger


def test_drop_unreferenced_decls_reads_a_name_with_inner_underscores_whole():
    drop = ask_compose._drop_unreferenced_decls
    assert drop("A\n  const _REPLY_SCHEMA = {};\n  const _REPLY_SCHEMA_REDS = {};\n  _use(_REPLY_SCHEMA_REDS);\nB") == (
        "A\n  const _REPLY_SCHEMA_REDS = {};\n  _use(_REPLY_SCHEMA_REDS);\nB"
    )
    for name in ("_STAGED_INLINE", "_STAGED_RESUME", "_RUN_TOKEN"):
        kept = f"A\nconst {name} = {{}};\nB"
        assert drop(kept) == kept, name


def test_packed_expressions_leave_a_negated_slices_test_inline():
    has, negated = ask_compose._HAS_SLICES_JS, ask_compose._HAS_SLICES_JS.replace("r && r.", "r && !r.", 1)
    script = f"{ask_compose.ASK_MANIFEST_MARKER}m\nf((r) => ({has}));\ng((r) => ({has}));\nh((r) => ({negated}));\n"
    out = ask_compose._share_pure_exprs(script, ask_compose._PACKED_EXPRS)
    assert f"const _hasSlices = (r) => {has};" in out
    assert out.count("(r) => (_hasSlices(r))") == 2 and f"h((r) => ({negated}));" in out


_AUDIT_SHA = "073ff463b"


def test_coordination_delivery_prompt_opens_with_the_run_s_head():
    from coordinator_core.ops.dispatch_emit.emit import _BRIEF_PRECEDENCE_CLAUSE

    kw = dict(run_id=_RUN_ID, guard_js="!_halted")
    bare = ask_compose._coordination_delivery_js("_r", "tell the peer", **kw)
    assert bare.index(_BRIEF_PRECEDENCE_CLAUSE[:60]) < bare.index("Perform the requested peer message")
    other = ask_compose._coordination_delivery_js("_r", "tell the peer", head="HEAD", **kw)
    assert other.index("HEAD") < other.index("Perform the requested peer message")
    assert _BRIEF_PRECEDENCE_CLAUSE[:60] not in other


def test_coordination_delivery_prompt_falls_back_to_the_router_roster_before_unregistered():
    block = ask_compose._coordination_delivery_js("_r", "tell the peer", run_id=_RUN_ID, guard_js="!_halted")
    assert "session.peer_roster" in block
    assert "unimatrix-send.py --list" in block
    assert "record `unregistered` only when unimatrix-send exits non-zero refusing the name as unknown" in block
    assert "is never `unregistered` on that miss alone" in block
    assert "an address the roster does not list is `unregistered`" not in block


def _run_delivery_block(route: str, reply, *, em_brief: bool = False) -> dict:
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit.ask_brief import EM_BRIEF_VAR
    from coordinator_core.ops.dispatch_emit.emit import _SHARED_PATH_MARKER_DELIM
    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    block = ask_compose._coordination_delivery_js(
        "_route", "ask the peers", run_id=_RUN_ID, guard_js="!_halted",
        **({"head": f"{_SHARED_PATH_MARKER_DELIM}{EM_BRIEF_VAR}{_SHARED_PATH_MARKER_DELIM}"} if em_brief else {}),
    )
    script = f"""
        const {EM_BRIEF_VAR} = 'EM CONTEXT\\n';
        const _route = {json.dumps(route)};
        const _halted = null;
        const _runId = {json.dumps(_RUN_ID)};
        const prompts = [];
        const agent = async (prompt, opts) => {{
            prompts.push(prompt);
            if ({json.dumps(reply)} === 'throw') throw new Error('agent died');
            return {json.dumps(reply)};
        }};
        async function run() {{
            {block}
        }}
        run().then(out => console.log(JSON.stringify({{out, prompts}})));
    """
    done = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, **no_console_creationflags())
    return json.loads(done.stdout)


def _entry(name: str, state: str, **extra) -> dict:
    return {"recipient": name, "state": state, **extra}


def test_a_held_recipient_without_a_message_id_ends_the_delivery_incomplete_naming_it():
    out = _run_delivery_block("message", {"recipients": [_entry("a", "delivered"), _entry("b", "held")]})["out"]
    halted = out["halted_by"]
    assert (halted["halted"], halted["kind"], halted["route"]) == ("incomplete", "incomplete", "message")
    assert halted["reason"] == "not delivered: b(held)"
    assert [r["state"] for r in halted["recipients"]] == ["delivered", "held"]
    assert "delivery_receipt" not in out
    assert "delivery_pending" not in out


def test_a_held_recipient_with_a_message_id_returns_delivery_pending_not_incomplete():
    reply = {"recipients": [_entry("a", "delivered", receipt="ok"), _entry("b", "held", msg_id="m1")]}
    out = _run_delivery_block("peer-handoff", reply)["out"]
    assert out["delivery_pending"] == [{"recipient": "b", "msg_id": "m1"}]
    assert out["reason"] == "handed over, delivery pending: b (message m1)"
    assert "halted_by" not in out and "delivery_receipt" not in out
    assert [r["msg_id"] for r in out["recipients"]] == ["", "m1"]


@pytest.mark.parametrize("placeholder", ["none", "None", "NULL", "unknown", "N/A", "m 1", "  "])
def test_a_held_recipient_with_a_placeholder_message_id_stays_incomplete(placeholder):
    out = _run_delivery_block("peer-handoff", {"recipients": [_entry("b", "held", msg_id=placeholder)]})["out"]
    assert out["halted_by"]["kind"] == "incomplete"
    assert out["halted_by"]["reason"] == "not delivered: b(held)"
    assert "delivery_pending" not in out


@pytest.mark.parametrize("state", ["refused", "unregistered"])
def test_a_refused_recipient_beside_a_pending_one_halts_incomplete_naming_both(state):
    reply = {"recipients": [_entry("ghost", state), _entry("b", "held", msg_id="m1")]}
    out = _run_delivery_block("peer-handoff", reply)["out"]
    assert out["halted_by"]["kind"] == "incomplete"
    assert out["halted_by"]["reason"] == f"not delivered: ghost({state}); delivery pending: b (message m1)"
    assert "delivery_pending" not in out


def test_a_held_recipient_on_a_peer_review_route_stays_incomplete_even_with_an_id():
    reply = {"recipients": [_entry("b", "held", msg_id="m1")]}
    out = _run_delivery_block("peer-review", reply)["out"]
    assert out["halted_by"]["kind"] == "incomplete"
    assert out["halted_by"]["reason"] == "not delivered: b(held)"
    assert "delivery_pending" not in out


@pytest.mark.parametrize("state", ["unregistered", "refused"])
def test_an_unregistered_or_refused_recipient_ends_the_delivery_incomplete(state):
    out = _run_delivery_block("peer-handoff", {"recipients": [_entry("ghost", state)]})["out"]
    assert out["halted_by"]["kind"] == "incomplete"
    assert out["halted_by"]["reason"] == f"not delivered: ghost({state})"


def test_every_recipient_delivered_returns_the_joined_receipt():
    reply = {"recipients": [_entry("a", "delivered", receipt="ok a"), _entry("b", "delivered", receipt="ok b")]}
    out = _run_delivery_block("coordination", reply)["out"]
    assert out["delivery_receipt"] == "a: ok a; b: ok b"
    assert "halted_by" not in out


@pytest.mark.parametrize("reply", [{}, {"recipients": []}, {"recipients": "a"}, {"reason": "no roster"}, "throw"])
def test_no_recipient_list_is_a_refusal_never_vacuously_delivered(reply):
    out = _run_delivery_block("message", reply)["out"]
    assert out["halted_by"]["kind"] == "refusal"
    assert "delivery_receipt" not in out


def test_a_peer_review_without_a_reply_is_incomplete_and_a_replied_one_is_delivered():
    waiting = {"recipients": [_entry("a", "delivered", receipt="sent", reply="lgtm"), _entry("b", "delivered", receipt="sent")]}
    out = _run_delivery_block("peer-review", waiting)["out"]
    assert out["halted_by"]["kind"] == "incomplete"
    assert out["halted_by"]["reason"] == "not delivered: b(awaiting reply)"
    replied = {"recipients": [_entry("a", "delivered", receipt="sent", reply="lgtm")]}
    assert "delivery_receipt" in _run_delivery_block("peer-review", replied)["out"]


def test_a_message_route_never_waits_for_a_reply():
    out = _run_delivery_block("message", {"recipients": [_entry("a", "delivered", receipt="sent")]})
    assert "delivery_receipt" in out["out"]
    assert f"{ask_compose.REVIEW_REPLY_WAIT_S} seconds" not in out["prompts"][0]
    review = _run_delivery_block("peer-review", {"recipients": [_entry("a", "delivered", reply="x")]})
    assert f"{ask_compose.REVIEW_REPLY_WAIT_S} seconds" in review["prompts"][0]
    assert "unimatrix-inbox" in review["prompts"][0]


def test_the_delivery_prompt_carries_the_em_context_when_a_brief_is_set():
    reply = {"recipients": [_entry("a", "delivered")]}
    assert _run_delivery_block("message", reply, em_brief=True)["prompts"][0].startswith("EM CONTEXT")
    assert "EM CONTEXT" not in _run_delivery_block("message", reply)["prompts"][0]


def test_the_scout_call_site_delivery_leg_carries_the_em_context_with_a_brief():
    from coordinator_core.ops.dispatch_emit.ask_brief import EM_BRIEF_VAR, EmBrief
    from coordinator_core.ops.dispatch_emit.emit import _BRIEF_PRECEDENCE_CLAUSE

    brief = EmBrief(text="## EM context (not the PM's words)\nwatch the peers", source="inline", context=())
    script = resolve_fragment_refs(unshare_agent_head(_compose(em_brief=brief)))
    start = script.index("_scoutedRaw?.delivery_route")
    end = script.index("\n  }", start)
    leg = script[start:end]
    assert leg.index(EM_BRIEF_VAR) < leg.index(_BRIEF_PRECEDENCE_CLAUSE[:60]) < leg.index("Perform the requested peer message")


def test_incomplete_is_a_registered_halt_kind():
    from coordinator_core.ops.dispatch_emit import halt_remedy_class

    assert halt_remedy_class.HALT_REMEDY["incomplete"] == (halt_remedy_class.DECISION, None)
    assert not halt_remedy_class.is_mechanical("incomplete")


def test_a_composed_peer_handoff_script_emits_the_submit_em_context_sha_in_the_delivery_brief():
    from coordinator_core.ops.dispatch_emit.ask_brief import EM_BRIEF_VAR, EmBrief

    brief = EmBrief(text=f"## EM context (not the PM's words)\naudit commits {_AUDIT_SHA}", source="inline", context=())
    with_brief = _compose(em_brief=brief)
    decl = next(ln for ln in with_brief.splitlines() if ln.lstrip().startswith(f"const {EM_BRIEF_VAR} ="))
    assert _AUDIT_SHA in decl
    leg = resolve_fragment_refs(unshare_agent_head(with_brief)).split("Perform the requested peer message")[0]
    assert EM_BRIEF_VAR in leg[leg.rindex("agent(") :]
    without = _compose()
    assert _AUDIT_SHA not in without and EM_BRIEF_VAR not in without
    assert "Perform the requested peer message" in without
