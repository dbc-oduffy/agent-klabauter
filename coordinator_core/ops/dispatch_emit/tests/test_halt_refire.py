"""halt_refire: envelope builder, validator, and the emitted finaliser body."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

_CALL = "Workflow({ script: 'x' })"
_RESUME_CALL = "Workflow({ resumeFromRunId: 'r1' })"


def _env(**kw):
    base = dict(call=_CALL, run_id="r1", sizing="s.yaml", halted="review_blocked")
    base.update(kw)
    return hr.refire_next_action(**base)


def test_adopt_route_accepted_and_unknown_route_refused() -> None:
    ok = hr.exit_next_action(reason="orphan", route=hr.ROUTE_ADOPT, call="coordinator-invoke dispatch.adopt_orphaned_run '{}'")
    assert hr.ROUTE_ADOPT == "adopt" and hr.is_exit_next_action(ok)
    assert not hr.is_exit_next_action({**ok, "route": "resurrect"})
    assert not hr.is_exit_next_action({**ok, "call": "Workflow({ script: 'x' })"})


def test_orphaned_envelopes_carry_resume_phase() -> None:
    assert _env(halted="orphaned_staged")["resume"]["phase"] == "execute"
    assert _env(halted="orphaned_planned")["resume"]["phase"] == "plan_review"
    assert "phase" not in _env(halted="orphaned")["resume"]


def test_builder_output_passes_validator() -> None:
    assert hr.is_refire_next_action(_env())


def test_each_legacy_kind_maps_into_input_with_fields_intact() -> None:
    for legacy_kind, mapped in hr.LEGACY_INPUT_KIND.items():
        legacy = {"kind": legacy_kind, "rulings": [{"id": "J1"}], "x": 1}
        inp = hr.legacy_input(legacy)
        assert inp["kind"] == mapped and inp["legacy_kind"] == legacy_kind
        assert inp["rulings"] == [{"id": "J1"}] and inp["x"] == 1
        assert hr.is_refire_next_action(_env(input=inp))


def test_hand_repair_text_fails_validator() -> None:
    assert not hr.is_refire_next_action(_env(detail="Fix the unapplied findings"))
    assert not hr.is_refire_next_action(_env(call=_CALL + " then fix the file"))


def test_two_workflow_calls_fail() -> None:
    assert not hr.is_refire_next_action(_env(call=_CALL + "; " + _CALL))


def test_stage_defaults_none_and_passes_through() -> None:
    assert _env()["resume"]["stage"] is None
    handle = {"opaque": [1, 2]}
    assert _env(stage=handle)["resume"]["stage"] is handle


def test_stage_js_lands_verbatim() -> None:
    js = hr.refire_next_action_js("C", "L", "K", "D", stage_js="_halted.hnd_x")
    assert "stage: _halted.hnd_x" in js
    assert "stage: null" in hr.refire_next_action_js("C", "L", "K", "D")


_ASK_CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "state/sizings/s.yaml", "resume_run_id": "r1"}})'
_NATIVE = 'coordinator-invoke engine_ask.submit \'{"sizing":"state/sizings/s.yaml","resume_run_id":"r1"}\''


def test_codex_host_refire_is_the_cli_submit_with_no_workflow_call() -> None:
    env = _env(call=_ASK_CALL, host="codex")
    assert env["call"] == _NATIVE and "Workflow" not in env["call"]
    assert hr.is_refire_next_action(env, host="codex")


def test_claude_host_refire_is_unchanged_and_codex_validator_refuses_it() -> None:
    env = _env(call=_ASK_CALL, host=None)
    assert env["call"] == _ASK_CALL and hr.is_refire_next_action(env)
    assert not hr.is_refire_next_action(env, host="codex")


def test_detect_host_reads_the_launcher_identity_env() -> None:
    assert hr.detect_host({"CODEX_THREAD_ID": "t1"}) == "codex"
    assert hr.detect_host({"CLAUDECODE": "1"}) is None and hr.detect_host({}) is None
    assert _env(call=_ASK_CALL)["call"] == _ASK_CALL


def test_workflow_resume_call_is_not_rewritten() -> None:
    assert hr.host_native_call(_RESUME_CALL, "codex") == _RESUME_CALL


def test_js_host_native_only_for_a_workflowless_host() -> None:
    assert "_hostNativeCall" not in hr.refire_next_action_js("C", "L", "K", "D", host=None)
    assert "call: _hostNativeCall(_withFootprint(C))" in hr.refire_next_action_js("C", "L", "K", "D", host="codex")


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_host_native_call_matches_python(tmp_path: Path) -> None:
    js = hr.refire_next_action_js(json.dumps(_ASK_CALL), "_halted.next_action", "'refusal'", "'why'", host="codex")
    script = (
        "let _runId='r1', _sizingRel='s';\nlet _halted={refused:'', next_action:'x'};\n" + js
        + "\n_refireNextAction();\nconsole.log(_halted.next_action.call);"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout
    assert out.strip() == _NATIVE


def test_usage_limit_workflow_resume_passes() -> None:
    assert hr.is_refire_next_action(_env(op=hr.OP_WORKFLOW_RESUME, call="resume with resumeFromRunId r1 via Workflow"))
    assert not hr.is_refire_next_action(_env(op=hr.OP_WORKFLOW_RESUME, call="no handle here"))


def test_ruling_input_quoting_fix_the_still_passes() -> None:
    inp = {"kind": "rule", "rulings": [{"id": "J1", "ask": "Fix the thing?"}]}
    assert hr.is_refire_next_action(_env(input=inp))


def test_all_owed_prefix_in_js_maps_to_em_discharge() -> None:
    js = hr.refire_next_action_js("C", "L", "K", "D")
    assert json.dumps(hr.ALL_OWED_PREFIX) in js and "em-discharge" in js


def test_exempt_and_fanned_sets() -> None:
    assert hr.ENVELOPE_EXEMPT_KINDS == ("parked", "no-op")
    assert hr.FANNED_KINDS == ("split", "research")
    assert hr.INPUT_BY_HALT == {"design-review": "touchpoint", "usage_limit": "wait"}


def test_usage_limit_spelling_matches_ask_compose() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    assert hr.HALT_USAGE_LIMIT == ask_compose.HALT_USAGE_LIMIT


def test_bad_shapes_fail() -> None:
    assert not hr.is_refire_next_action("a string")
    assert not hr.is_refire_next_action(_env(run_id=""))
    assert not hr.is_refire_next_action(_env(input={"kind": "bogus"}))
    assert not hr.is_refire_next_action(_env(op="other"))


def test_js_embeds_each_constant_and_is_idempotent() -> None:
    js = hr.refire_next_action_js("C", "L", "K", "D")
    for const in (hr.ENVELOPE_EXEMPT_KINDS, hr.FANNED_KINDS, hr.LEGACY_INPUT_KIND, hr.INPUT_BY_HALT):
        assert json.dumps(list(const) if isinstance(const, tuple) else const) in js
    assert js.index("_legacy.kind === " + json.dumps(hr.REFIRE_KIND)) < js.index("_halted.next_action =")


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_runs_under_node(tmp_path: Path) -> None:
    js = hr.refire_next_action_js("'CALL'", "_halted.next_action", "_halted.halted", "'why'")
    script = (
        "let _runId='r', _sizingRel='s';\n"
        "let _halted={halted:'usage_limit', next_action:'Everything left is EM or operator work: x'};\n"
        + js
        + "\n_refireNextAction(); const a=JSON.stringify(_halted.next_action); _refireNextAction();"
        "\nconsole.log(JSON.stringify([JSON.parse(a), JSON.stringify(_halted.next_action)===a]));"
        "\nlet p={halted:'parked',next_action:'x'};_halted=p;_refireNextAction();"
        "\nconsole.log(p.next_action);"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout.splitlines()
    env, idem = json.loads(out[0])
    assert idem and env["op"] == "workflow-resume" and env["input"]["kind"] == "em-discharge"
    assert env["detail"].startswith(hr.ALL_OWED_PREFIX) and out[1] == "x"
