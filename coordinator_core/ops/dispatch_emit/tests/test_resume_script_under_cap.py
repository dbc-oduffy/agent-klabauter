"""A research-belt pre-planning leg is carried once in the composed ask script, the staged twin riding its spawn flag.

Production form: `compose_ask_script` with `staged_out` (the `dispatch.emit` call) over the production plan-blitz size.
The delivered size of a resume with carried revise notes is measured against the runner cap.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT, _padded_plan_blitz_text

_LEG = "await _beltLeg('pre-planning'"


@pytest.fixture
def _belt_inputs(monkeypatch, tmp_path):
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    providers = [
        {"plugin": name, "agent_type": f"{name}:worker", "model": "sonnet", "min_sizing": "M",
         "research_items_any_size": False, "any_size": False, "missing": False}
        for name in ("alpha-plug", "beta-plug")
    ]
    monkeypatch.setattr(ask_compose, "_resolve_belts", lambda *_a, **_k: (providers, providers, []))
    _write_sizing(tmp_path)
    return tmp_path


def _compose(root, **kw) -> str:
    return ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=_padded_plan_blitz_text(), staged_out={},
        chain_hop=True, in_run_commit=True, **kw,
    )


def _leg_call(script: str) -> str:
    return script.split(_LEG, 1)[1].split("_beltBasisClause", 1)[0].replace(" ", "")


def test_the_launcher_child_belt_leg_is_carried_once_and_spawns_unless_staged(_belt_inputs):
    script = _compose(_belt_inputs, launcher_child=True)
    assert script.count(_LEG) == 1
    call = _leg_call(script)
    assert "spawn:!((_STAGED_RESUME)||(_gate.resume_plan&&_gate.resume_plan!==" in call
    assert "spawn:false" not in call and "spawn:true" not in call


_RUNNER_CAP = 524288


@pytest.fixture
def _refire_inputs(monkeypatch):
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    token = ask_compose._STAGE_FLOOR.set(600)
    yield
    ask_compose._STAGE_FLOOR.reset(token)


def _refire_compose(root, sink):
    from coordinator_core.benchmarks.ask_script_bytes_probe import REFIRE_PRIOR_RUN_IDS, refire_notes

    _write_sizing(root)
    return ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=_padded_plan_blitz_text(), staged_out=sink,
        launcher_child=True, chain_hop=True, in_run_commit=True, restore_evicted_run=True,
        carried_notes=refire_notes(24), prior_run_ids=REFIRE_PRIOR_RUN_IDS,
    )


def test_a_refire_with_revise_notes_composes_under_the_runner_cap_and_a_tighter_cap_stages_more(
    _refire_inputs, monkeypatch, tmp_path
):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _RUNNER_CAP)
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script

    first: dict = {}
    base = len(deliver_script(_refire_compose(tmp_path / "a", first)).encode("utf-8"))
    assert base <= _RUNNER_CAP

    tight = base - 1
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", tight)
    second: dict = {}
    script = _refire_compose(tmp_path / "b", second)
    assert len(deliver_script(script).encode("utf-8")) <= tight
    # Counted in text, not files: the last tier also merges neighbouring files into one.
    assert sum(map(len, second.values())) > sum(map(len, first.values()))

    with pytest.raises(ask_compose.AskComposeRefused):
        _refire_compose(tmp_path / "c", None)


def test_the_cap_binds_the_delivered_script_not_the_portable_form(_refire_inputs, monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    with monkeypatch.context() as baseline:
        baseline.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", ())
        base = len(_refire_compose(tmp_path / "a", {}).encode("utf-8"))
    growth = 3000
    monkeypatch.setattr(ask_staged_prompts, "bind_script_literals", lambda js: js + "\n// " + "x" * growth)
    cap = base + growth // 3
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    script = _refire_compose(tmp_path / "b", {})
    assert len(ask_staged_prompts.deliver_script(script).encode("utf-8")) <= cap


def test_a_printed_resume_command_carries_the_session_and_caller_the_op_requires(monkeypatch):
    import json

    from coordinator_core.ops.dispatch_emit import halt_refire

    call = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "s.yaml", "resume_run_id": "r1"}})'
    printed = halt_refire.host_native_call(call, "codex", session_id="sess-1")
    assert json.loads(printed.split("'", 1)[1].rsplit("'", 1)[0]) == {
        "sizing": "s.yaml", "resume_run_id": "r1", "session_id": "sess-1", "caller": "codex-em",
    }
    token = halt_refire.RESUME_SESSION_ID.set("sess-2")
    try:
        assert '"session_id":"sess-2"' in halt_refire.host_native_call(call, "codex")
        assert '"session_id":"sess-2"' in halt_refire.refire_next_action_js("C", "L", "K", "D", host="codex").replace(" ", "")
    finally:
        halt_refire.RESUME_SESSION_ID.reset(token)
    assert halt_refire.host_native_call(call, None) == call


def test_the_composed_halt_helper_embeds_the_composing_session(_refire_inputs, monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import halt_refire

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(halt_refire, "detect_host", lambda env=None: "codex")
    _write_sizing(tmp_path)
    script = ask_compose.compose_ask_script(
        repo_root=str(tmp_path), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id="sess-xyz",
        script_path="scratch/warp/x.mjs", plan_blitz_text=_padded_plan_blitz_text(), staged_out={},
        launcher_child=True, chain_hop=True, in_run_commit=True,
    )
    assert '"session_id":"sess-xyz"' in script.replace(" ", "") and '"caller":"codex-em"' in script.replace(" ", "")


def test_the_plain_belt_leg_is_carried_once_and_spawns_unless_the_plan_resumes(_belt_inputs):
    script = _compose(_belt_inputs)
    assert script.count(_LEG) == 1
    call = _leg_call(script)
    assert "spawn:!((_gate.resume_plan&&_gate.resume_plan!==" in call
    assert "_STAGED_RESUME" not in call


def test_large_carried_requirements_stay_in_the_run_prompt_file(_refire_inputs, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script

    body = "\n".join(f"Requirement paragraph {i:04}: " + "x" * 110 for i in range(1100))
    monkeypatch.setattr(ask_compose, "_revise_register_rows", lambda *args: [{"id": "R901", "text": body}])
    sink: dict = {}
    script = _refire_compose(tmp_path, sink)
    assert len(deliver_script(script).encode("utf-8")) <= _RUNNER_CAP
    assert "revise-requirements.md" in script and "R901" in script
    assert "Requirement paragraph 0000" not in script
    assert body.splitlines()[0] in sink["revise-requirements"]
    assert body.splitlines()[-1] in sink["revise-requirements"]
