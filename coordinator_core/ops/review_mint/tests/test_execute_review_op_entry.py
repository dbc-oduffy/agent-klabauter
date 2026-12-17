"""compose_execute_review folds a review-wave op entry into its first judgment agent's call."""

import dataclasses
import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.review_mint.execute_review import _op_fold_clause_js, compose_execute_review
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _ratio_review


def _compose(review):
    return compose_execute_review(
        review,
        stage_schemas=_STAGE_SCHEMAS,
        plan_path="docs/plans/example.md",
        run_base_sha="a" * 40,
        declared_paths=["x.py"],
        executor_rows=9,
    )


def _with_op(review, **changes):
    op_agent = dataclasses.replace(
        review.review_wave[0], agent_type="dispatch.test_leg", op="dispatch.test_leg", model=None, effort=None, **changes
    )
    return dataclasses.replace(review, review_wave=[*review.review_wave, op_agent])


def test_model_only_wave_still_composes():
    assert "coordinator:op-relay" not in "\n".join(js for _, js in _compose(_ratio_review()))


def test_op_entry_composes_no_op_relay_leg_and_rides_the_first_judgment_agent():
    script = "\n".join(js for _, js in _compose(_with_op(_ratio_review(), per="run")))
    assert script.count("agentType: 'coordinator:op-relay'") == 1
    assert script.index("agentType: 'coordinator:op-relay'") > script.index("setTimeout")
    assert "coordinator-invoke dispatch.test_leg" in script
    assert "--bare" in script
    assert script.count("coordinator-invoke dispatch.test_leg") == 2
    assert '"op_replies"' in script


def test_the_op_command_prefixes_the_first_non_op_whole_diff_agent_prompt():
    review = _with_op(_ratio_review(), per="run")
    script = "\n".join(js for _, js in _compose(review))
    carrier_call = script[script.rindex("agent(", 0, script.index("coordinator-invoke dispatch.test_leg")) :]
    assert carrier_call.index("coordinator-invoke dispatch.test_leg") < carrier_call.index("Review this run")


def test_per_slice_op_entry_is_still_refused():
    with pytest.raises(ValueError, match="dispatch.test_leg"):
        _compose(_with_op(_ratio_review(), per="slice"))


def test_a_wave_with_no_judgment_agent_to_carry_the_op_relays_it_on_the_floor_leg():
    review = _with_op(_ratio_review(), per="run")
    only_op = dataclasses.replace(review, review_wave=[review.review_wave[-1]])
    script = "\n".join(js for _, js in _compose(only_op))
    assert "agentType: 'coordinator:op-relay'" in script
    assert "model: 'haiku'" in script
    assert script.count("coordinator-invoke dispatch.test_leg") == 1
    assert "_opCarrierReplies" not in script


def _compose_js(review, **kw):
    return "\n".join(
        js
        for _, js in compose_execute_review(
            review,
            stage_schemas=_STAGE_SCHEMAS,
            plan_path=kw.pop("plan_path", "docs/plans/example.md"),
            run_base_sha="a" * 40,
            declared_paths=["x.py"],
            executor_rows=9,
            **kw,
        )
    )


def test_gated_op_entry_emits_the_skipped_branch():
    script = _compose_js(_with_op(_ratio_review(), per="run", tiers=("full",)), tier_js="_tier")
    assert '["full"].includes(_tier) ? (' in script
    assert "excludes dispatch.test_leg" in script


def test_ungated_op_entry_emits_no_tier_gate():
    script = _compose_js(_with_op(_ratio_review(), per="run"), tier_js="_tier")
    assert '["full"].includes(_tier)' not in script
    assert "excludes dispatch.test_leg" not in script


def test_op_entry_is_verify_only_guarded_unless_prep_runs_in_wave():
    review = _with_op(_ratio_review(), per="run")
    assert "_verifyOnly ?" in _compose_js(review)
    assert "verify-only" in _compose_js(review)
    in_wave = _compose_js(review, prep_in_wave=True)
    assert "coordinator-invoke dispatch.test_leg" in in_wave
    assert "() => _verifyOnly ? (" not in in_wave


def test_single_quote_in_plan_path_cannot_break_the_command():
    script = _compose_js(_with_op(_ratio_review(), per="run"), plan_path="docs/plans/it's.md")
    command = script[script.index("coordinator-invoke dispatch.test_leg") :].split("--bare", 1)[0]
    assert "it\\'\\\\\\'\\'s.md" in command


def test_op_entry_keeps_the_direct_engine_op_branch_and_reads_the_fold_otherwise():
    script = "\n".join(js for _, js in _compose(_with_op(_ratio_review(), per="run")))
    direct = "engineOp.directRun) ? (async () => { let _r = await (() => engineOp('dispatch.test_leg', { plan_path: 'docs/plans/example.md', run_base_sha: '" + "a" * 40 + "' }))();"
    assert direct in script
    assert "_opCarrierReplies.then(" in script
    assert "dispatch.test_leg folded reply unusable: " in script
    assert "engineOp.directRun) || _opCarrierSpent ? '' : (_opCarrierSpent = true," in script
    assert "let _opCarrierSpent = false;" in script


def test_op_entry_splices_a_runtime_run_base_instead_of_its_escaped_marker():
    review = _with_op(_ratio_review(), per="run")
    script = "\n".join(
        js for _, js in compose_execute_review(
            review, stage_schemas=_STAGE_SCHEMAS, plan_path="docs/plans/example.md",
            run_base_sha="\x01_runBase\x01", declared_paths=["x.py"], executor_rows=9,
        )
    )
    assert "\u0001" not in script
    assert "run_base_sha: _runBase }" in script
    assert "_runBase" in script


def _run_wave(direct_run, carrier_reply, engine_js="async (op) => ({ verdict: 'direct:' + op })", relay_replies=None):
    """Run the emitted wave block under node with agent stubbed; returns prompts, wave slots and logs."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    block = dict(_compose(_with_op(_ratio_review(), per="run")))["Review wave"]
    body = "\n".join(ln for ln in block.splitlines() if not ln.lstrip().startswith("phase("))
    prep = {"verdict": "SINGLE", "product_files": 1, "slices": [], "whole_diff_path": "d/w.diff",
            "whole_diff_sidecars": {"personas": []}}
    script = (
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = false; const _prompts = []; const _logs = [];\n"
        "const _testLegPollMs = 1; let _engineCalls = 0; const _relayReplies = " + json.dumps(relay_replies or []) + ";\n"
        f"const engineOp = Object.assign({engine_js}, {{ directRun: {json.dumps(direct_run)} }});\n"
        "const log = (m) => _logs.push(m);\n"
        "const agent = async (p, o) => { _prompts.push(p); "
        "if (p.includes('Run this one engine command')) return _relayReplies.shift(); "
        f"return p.includes('coordinator-invoke dispatch.test_leg') ? {json.dumps(carrier_reply)} : {{ verdict: 'APPROVED' }}; }};\n"
        "const parallel = (fns) => Promise.all(fns.map(f => f()));\n"
        f"(async () => {{ {body}\n console.log(JSON.stringify({{ prompts: _prompts, wave: _reviewWave, logs: _logs, engineCalls: _engineCalls }})); }})();"
    )
    out = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


def test_folded_op_reply_reaches_the_op_slot_and_never_the_carrier_slot():
    carrier_reply = {"verdict": "APPROVED", "op_replies": {"dispatch.test_leg": {"verdict": "PASS", "n": 3}}}
    result = _run_wave(False, carrier_reply)
    assert any("coordinator-invoke dispatch.test_leg" in p for p in result["prompts"])
    assert result["wave"][-1] == {"verdict": "PASS", "n": 3}
    assert all("op_replies" not in (slot or {}) for slot in result["wave"])


def test_direct_run_calls_the_op_in_process_and_sends_no_op_command_to_any_agent():
    result = _run_wave(True, {"verdict": "APPROVED"})
    assert not any("coordinator-invoke dispatch.test_leg" in p for p in result["prompts"])
    assert result["wave"][-1] == {"verdict": "direct:dispatch.test_leg"}


_ENGINE_STARTED_THEN_VERDICT = (
    "async (op, p) => { _engineCalls++; "
    "if (p.wait !== undefined) throw new Error('wait passed'); "
    "return _engineCalls < 3 ? { status: _engineCalls === 1 ? 'test-leg-started' : 'test-leg-running' } "
    ": { verdict: 'PASS', status: 'done' }; }"
)


def test_direct_run_repolls_the_engine_op_until_a_reply_carries_a_verdict():
    result = _run_wave(True, {"verdict": "APPROVED"}, engine_js=_ENGINE_STARTED_THEN_VERDICT)
    assert result["engineCalls"] == 3
    assert result["wave"][-1] == {"verdict": "PASS", "status": "done"}


def test_direct_run_does_not_repoll_a_reply_that_already_has_a_verdict():
    engine = "async () => { _engineCalls++; return { verdict: 'FAIL', status: 'test-leg-started' }; }"
    result = _run_wave(True, {"verdict": "APPROVED"}, engine_js=engine)
    assert result["engineCalls"] == 1
    assert result["wave"][-1]["verdict"] == "FAIL"


def test_folded_run_re_relays_the_same_command_while_the_leg_is_pending():
    carrier = {"verdict": "APPROVED", "op_replies": {"dispatch.test_leg": {"status": "test-leg-started"}}}
    relays = [{"status": "test-leg-running"}, {"verdict": "PASS"}]
    result = _run_wave(False, carrier, relay_replies=relays)
    relayed = [p for p in result["prompts"] if "Run this one engine command" in p]
    assert len(relayed) == 2 and all("coordinator-invoke dispatch.test_leg" in p and "--wait" not in p for p in relayed)
    assert result["wave"][-1] == {"verdict": "PASS"}


def test_folded_run_with_a_verdict_never_re_relays():
    carrier = {"verdict": "APPROVED", "op_replies": {"dispatch.test_leg": {"verdict": "PASS"}}}
    result = _run_wave(False, carrier)
    assert not any("Run this one engine command" in p for p in result["prompts"])


def test_a_carrier_reply_missing_the_op_reply_logs_and_nulls_the_op_slot():
    result = _run_wave(False, {"verdict": "APPROVED"})
    assert result["wave"][-1] is None
    assert any("dispatch.test_leg folded reply unusable: " in m for m in result["logs"])


def test_a_retried_carrier_prompt_carries_the_op_command_only_the_first_time():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    clause = _op_fold_clause_js(["coordinator-invoke dispatch.test_leg '{}' --bare"])
    script = (
        "let _opCarrierSpent = false; const engineOp = undefined;\n"
        f"const first = {clause}; const retry = {clause};\n"
        "console.log(JSON.stringify({ first, retry }));"
    )
    out = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    prompts = json.loads(out.stdout)
    assert "coordinator-invoke dispatch.test_leg" in prompts["first"]
    assert prompts["retry"] == ""
