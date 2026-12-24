"""Reverify's tests re-run and criterion judge are one `Verify` agent on the judge's type."""

from __future__ import annotations

import json
import re

import pytest

from coordinator_core.bash_guards.guard_heavy_command_admission import _VERIFIER_TYPES
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.review_mint.execute_review import (
    compose_execute_review,
    resolve_operative_criterion_for_plan,
)
from coordinator_core.ops.review_mint.roster import parse_execute_review
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _v5_fragment

_JUDGE_TYPE = "coordinator:exit-criterion-judge"
_CLAIMS = [{"claim": "adds the frobnicator", "anchor": "no frob.py in diff"}]


def _compose(*, rerun_tests=True, with_judge=True, host_degraded=False) -> str:
    fragment = _v5_fragment()
    if with_judge:
        fragment["execute_review"]["stages"].append(
            {"kind": "judge", "agents": [{"agentType": _JUDGE_TYPE, "model": "sonnet",
                                          "effort": "low", "schema": "judge-result"}]}
        )
    schemas = {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}},
                                                  "required": ["status"]}}
    return rd.compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md", run_record_rel="r.md",
        plan_id="pln-1", run_base_sha="a" * 40, head_sha="b" * 40, claims=_CLAIMS,
        rerun_tests=rerun_tests, host_degraded=host_degraded,
    )


def test_the_merged_arm_composes_one_verify_agent_and_no_tests_rerun_agent():
    script = _compose()

    assert "Tests re-run" not in script and "Criterion judge" not in script
    assert script.count("agent(") == 2  # delivery verifier + verify
    assert "phase('Verify')" in script
    assert script.count(f"agentType: '{_JUDGE_TYPE}'") == 1


def test_the_verify_prompt_carries_the_test_step_then_the_judge_brief():
    script = _compose()

    step_one = script.index("Step 1 -- scoped tests")
    step_two = script.index("Step 2 -- criterion verdict")
    assert step_one < script.index("python3") < step_two
    assert "never the verdict itself" in script


def test_the_tests_brief_runs_retest_targeted_isolated_export_and_reports_both_results():
    script = _compose()
    step = script[script.index("Step 1 -- scoped tests"):script.index("Step 2 -- criterion verdict")]

    assert "--retest-targeted" in step and "--isolated-export" in step and "--poll" in step
    assert "`export` and `live`" in step
    assert "Never build an export yourself" in step
    assert "never report the `live` working-tree result in its place" in step


def test_the_test_runner_sidecar_clause_does_not_reach_the_merged_prompt():
    script = _compose()

    assert "Write your record and return sidecar_path" not in script
    assert "omit sidecar_path" in script


def test_the_verify_type_is_admitted_by_the_heavy_command_guard():
    emitted = set(re.findall(r"agentType: '([^']*)'", _compose()))

    assert _JUDGE_TYPE in emitted
    assert _JUDGE_TYPE in _VERIFIER_TYPES


def test_the_verify_schema_requires_judge_and_leaves_sidecar_path_optional():
    script = _compose()
    start = script.index('schema: {"additionalProperties": false, "properties": {"judge"')
    decoder = json.JSONDecoder()
    schema, _ = decoder.raw_decode(script[start + len("schema: "):])

    assert schema["required"] == ["judge"]
    assert set(schema["properties"]) == {"test", "judge"}
    assert "sidecar_path" not in schema["properties"]["test"]["required"]


def test_the_returned_fields_keep_their_shape():
    script = _compose()

    assert "const _tests = _verify.test ?? null;" in script
    assert "const _judge = _verify.judge ?? null;" in script
    assert "criterion: _judge ?" in script and "tests: _tests ?" in script


def test_without_a_judge_the_standalone_tests_leg_composes_as_before():
    script = _compose(with_judge=False)

    assert "Tests re-run" in script and "Write your record and return sidecar_path" in script
    assert "Verify" not in script


def test_without_a_tests_rerun_the_judge_composes_as_before():
    script = _compose(rerun_tests=False)

    assert "Criterion judge" in script and "Verify" not in script and "_tests" not in script


def test_a_degraded_host_merges_the_two_legs_like_any_other():
    script = _compose(host_degraded=True)

    assert script == _compose()
    assert "Verify" in script and "Tests re-run" not in script


_MUSE_KEPT = (
    'The complete full-index binary patch state/audits/2026-12-24-muse-card-14bb6e6600b.patch applies'
    ' to exact 14bb6e6600b4224dc22c9d88d2344d0eccc25855 and changes exactly the six authorized '
    'product paths, and at the default headless-em-launch muse invocation the existing Muse '
    'SessionStart consumer delivers the exact 42-byte predicate once for an authentic launcher-minted'
    ' same-session same-launch grant, with an inclusive +128 UTF-8 byte maximum including framing, '
    'unchanged ask and seed bytes, worker precedence and silent +0 for missing, malformed, expired, '
    'stale, env-only, foreign, repeated, resume and compaction cases, while a failed no-grant start '
    'is attempted once, stale claim markers are cleared without reopening spent grants under '
    'concurrency, hook faults allow startup, Windows and macOS shim PID mismatches log internally '
    'without session output or secrets, only Muse takes the grant lock, the offline comparator runs '
    'the product path, the native test requires explicit opt-in, and tests covering touched files '
    'pass'
)
_MUSE_TAIL = (
    '. The offline entry points are coordinator/bin/headless-em-launch.py main with default Muse '
    'arguments and coordinator_core/session/host_session_registry.py main with --event SessionStart '
    '--provider muse. Run with-suite-mutex -- pytest coordinator/bin/tests/test_headless_em_launch.py'
    ' -k test_muse_offline_echo_comparator_product'
)


@pytest.mark.parametrize("with_delivery", [True, False])
def test_default_delivery_and_judge_use_inherited_muse_clauses(monkeypatch, tmp_path, with_delivery):
    root = tmp_path / "repo"
    plan = "docs/plans/2026-12/fixture.md"
    sizing = "state/sizings/2026-12/fixture.yaml"
    kept = _MUSE_KEPT
    doc = {
        "plan_id": "fixture",
        "prime_exit_criterion": {"statement": kept + _MUSE_TAIL, "derived_from": sizing},
    }
    (root / plan).parent.mkdir(parents=True)
    (root / plan).write_text("---\n" + json.dumps(doc) + "\n---\n", encoding="utf-8")
    (root / sizing).parent.mkdir(parents=True)
    (root / sizing).write_text(
        json.dumps({"exit_criterion": {
            "statement": kept + "; UNWIRED: pending",
            "accepted": {"source": "engine-size-rule"},
        }}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    fragment = _v5_fragment()
    stages = fragment["execute_review"]["stages"]
    stages.append({
        "kind": "judge",
        "agents": [{"agentType": _JUDGE_TYPE, "model": "sonnet", "effort": "low", "schema": "judge-result"}],
    })
    if not with_delivery:
        for stage in stages:
            stage["agents"] = [
                agent for agent in stage["agents"]
                if agent.get("agentType") != "coordinator:delivery-verifier"
            ]
    schemas = {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}}}}
    script = rd.compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path=plan, run_record_rel=plan,
        plan_id=doc["plan_id"], run_base_sha=None, head_sha="HEAD", claims=[], repo_root=root,
    )
    verifier, judge = script.split("const _judge = await ", 1)
    full = kept + _MUSE_TAIL
    assert full in judge
    assert "take precedence only in a conflict" in judge
    assert (full in verifier) is with_delivery

    criterion = resolve_operative_criterion_for_plan(plan, root)
    assert criterion.statement == full
    assert criterion.inherited == kept
    if with_delivery:
        phases = compose_execute_review(
            parse_execute_review(fragment), stage_schemas=schemas, plan_path=plan,
            run_base_sha="a" * 40, declared_paths=[plan], criterion=criterion,
        )
        assert any(full in phase and "take precedence only in a conflict" in phase for _, phase in phases)
