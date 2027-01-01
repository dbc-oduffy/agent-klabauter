"""A belt-gated engine-ask runs its belt legs natively: no `engineOp` in a leg, no relay agent, no `claude -p` spawn."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import ask_compose, emit, research_belt_legs as legs, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _STUB_KW, _plugin

_NODE = shutil.which("node")
_PROVIDERS = [{"plugin": "alpha-plug", "agent_type": "alpha-plug:scout", "model": "sonnet", "missing": False}]
_END_PROVIDERS = [{"plugin": "alpha-plug", "agent_type": "alpha-plug:checker", "model": "sonnet", "missing": False}]


def _compose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    kw = dict(
        repo_root="REPO", prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False,
    )
    try:
        return ask_compose.compose_ask_script(**kw)
    except Exception:
        return ask_compose.compose_ask_script(**kw, **_STUB_KW)


def test_the_composed_belt_script_has_no_relay_gate_and_only_the_guarded_staged_basis_publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = "".join(_compose(monkeypatch, tmp_path).split()).replace("_ZG('function')", "typeofengineOp==='function'")
    assert "_beltLeg('pre-planning'" in script and "_beltLeg('end-of-run'" in script
    assert "engineOpunavailable" not in script
    for token in ("research-belt-gate", "_beltGate", "engine_op_unavailable"):
        assert token not in script, token
    assert script.count("dispatch.research_belt_gate") == 1
    at = script.index("engineOp('dispatch.research_belt_gate'")
    assert "publish_staged:true" in script[at : at + 600]
    assert "typeofengineOp==='function'" in script[script.rindex("if(", 0, at) : at]
    belt_prelude = "\n".join(legs.prelude_js(_PROVIDERS, _END_PROVIDERS))
    assert "engineOp" not in belt_prelude and "op-relay" not in belt_prelude


def _run_leg_without_engine_op(leg_lines: list[str]) -> dict:
    body = "\n".join(legs.prelude_js(_PROVIDERS, _END_PROVIDERS) + leg_lines)
    program = (
        "(async () => {\n"
        "const REPO_ROOT = '/repo'; const _runId = 'run-1'; const _sizingRel = 's.yaml'; let _halted = null;\n"
        "const calls = [];\n"
        "async function agent(prompt, opts) { calls.push({ label: opts.label, agentType: opts.agentType }); return 'DONE /x'; }\n"
        f"{body}\n"
        "console.log(JSON.stringify({ calls, halted: _halted, engineOp: typeof engineOp }));\n"
        "})().catch((e) => { console.log(JSON.stringify({ threw: String(e && e.message || e) })); });\n"
    )
    out = subprocess.run(
        [_NODE, "-e", program], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_the_pre_planning_leg_reaches_its_research_agent_with_no_engine_op() -> None:
    leg = legs.pre_planning_leg_js(_PROVIDERS, repo_root="REPO", ask_text="wire the grapple hook")
    out = _run_leg_without_engine_op(leg)
    assert out == {"calls": [{"label": "pre-planning:alpha-plug", "agentType": "alpha-plug:scout"}], "halted": None, "engineOp": "undefined"}


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_the_end_of_run_leg_reaches_its_aligner_agent_with_no_engine_op() -> None:
    leg = legs.end_of_run_leg_js(_END_PROVIDERS, repo_root="REPO", ask_text="wire the grapple hook", changed_paths_js="['a.cpp']")
    out = _run_leg_without_engine_op(leg)
    assert out == {"calls": [{"label": "end-of-run:alpha-plug", "agentType": "alpha-plug:checker"}], "halted": None, "engineOp": "undefined"}


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_provider_that_is_not_installed_still_halts_the_leg_with_no_engine_op() -> None:
    missing = [{**_PROVIDERS[0], "missing": True}]
    out = _run_leg_without_engine_op(legs.pre_planning_leg_js(missing, repo_root="REPO", ask_text="x"))
    assert out["calls"] == [] and out["halted"]["cause"] == "agent_missing"


@pytest.mark.parametrize("os_name", ["nt", "posix"])
@pytest.mark.parametrize("codex", [False, True])
def test_the_hook_keeps_the_native_script_and_spawns_no_claude_p(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, os_name: str, codex: bool
) -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    script = tmp_path / "ask-x.workflow.mjs"
    script.write_text("export const meta = {}\nreturn { ok: true }\n", encoding="utf-8")
    payload = {
        "tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1",
        "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"ask": "do it"}},
    }
    emit_fn = lambda params, root: {"path": str(script), "run_id": "r1", "fire_args": {"repoRoot": str(tmp_path)}}  # noqa: E731

    def _no_spawn(*_a, **_k):
        raise AssertionError("a belt-gated engine-ask spawned a process")

    from coordinator_core.ops.workflow_fire import fire

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    monkeypatch.setattr(fire, "fire_workflow", _no_spawn)
    monkeypatch.setattr(hook, "_caller_is_codex", lambda: codex)
    fake_os = types.SimpleNamespace(**vars(os))
    fake_os.name = os_name
    monkeypatch.setattr(hook, "os", fake_os)
    env = hook.evaluate(payload, emit=emit_fn)
    out = env["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    assert out["updatedInput"] == {"scriptPath": str(script), "args": {"repoRoot": str(tmp_path)}}


def test_no_headless_belt_route_wiring_survives_in_the_engine_sources() -> None:
    root = Path(__file__).resolve().parents[3]
    needle = "belt_" + "headless"
    offenders = [
        str(p.relative_to(root)) for p in root.rglob("*.py")
        if "tests" not in p.parts and needle in p.read_text(encoding="utf-8", errors="replace")
    ]
    assert offenders == []
