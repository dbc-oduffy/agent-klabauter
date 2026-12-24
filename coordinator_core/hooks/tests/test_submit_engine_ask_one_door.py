"""`submit_engine_ask.evaluate` at default arguments: one fire reaches the roadmap run, and the only sizing-time halt is the EM-M-or-below vs engine-XL/XXL misalignment."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.complete
import yaml

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import ask_compose, ask_roadmap
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_MISALIGNED, HALT_ROOM
from coordinator_core.ops.dispatch_emit.ask_gate import gate

REL = "state/sizings/2026-11-01-one-door.yaml"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_RB = "export const meta = { name: 'rb', phases: [{ title: 'Synthesize', detail: 'x' }] };\nreturn { gate_report_path: 'g.json' };\n"
_BRIEF = "BRIEF-MARK prefer small"
_ROADMAP_FN = f"async function {ask_roadmap.ROADMAP_STAGE_FN}("
_OLD_HALTS = ("which this script does not embed", "the roadmap arm takes no EM brief")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    (root / "state" / "sizings").mkdir(parents=True)
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "600")
    monkeypatch.setattr(mod, "_DOOR_HOOK_READ_DEADLINE_S", 600.0)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    monkeypatch.setattr(ask_roadmap, "load_roadmap_blitz_text", lambda plugin_root=None: _RB)
    return root


def _put_sizing(root: Path, *, tshirt: str = "XXL", route: str = "roadmap", mode: str = "pm", xl_exit=None) -> None:
    doc = {
        "schema": "sizing-object", "name": "one door", "intent": "exercise the one door",
        "estimate": {"tshirt": tshirt, "provisional": True}, "route": route, "detents": [],
        "fork": None, "xl_exit": xl_exit, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-one-door-abc123", "interaction_mode": mode,
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-11-01", "mode": mode}},
        "pm_verbatims": [{"turn": 1, "text": "make it so"}],
    }
    (root / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _payload(root: Path, args) -> dict:
    return {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": args},
        "session_id": "sess-one-door",
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }


def _fire(root: Path, args) -> str:
    """The script the hook's answer runs; a raw ask or a sizing defers its emit, so its `dispatch.emit` runs here."""
    handed: list = []
    with patch.object(mod, "_EMIT_HAND_OFF", lambda _root, params, run_id: handed.append((params, run_id)) or True):
        hso = mod.evaluate(_payload(root, args))["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", hso
    if handed and "sizing" in args:
        params, run_id = handed[0]
        emitted = mod._default_emit({**params, "preminted_run_id": run_id}, root)
        assert emitted.get("path"), emitted
        return Path(emitted["path"]).read_text(encoding="utf-8")
    script = Path(hso["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    literal = re.search(r"^const PARAMS_FILE = (.*);$", script, re.M)
    if literal is None:
        return script
    params_file = root / json.loads(literal.group(1))
    emitted = mod._default_emit(json.loads(params_file.read_text(encoding="utf-8")), root)
    assert emitted.get("path"), emitted
    return Path(emitted["path"]).read_text(encoding="utf-8")


def _assert_reaches_roadmap(script: str) -> None:
    assert _ROADMAP_FN in script
    assert re.search(r"\.arm\s*===\s*'roadmap'", script)
    for text in _OLD_HALTS:
        assert text not in script


def test_ask_with_brief_reaches_the_roadmap_arm(repo) -> None:
    _assert_reaches_roadmap(_fire(repo, {"ask": "add the widget", "source": "pm", "brief": _BRIEF}))


def test_ask_without_brief_reaches_the_roadmap_arm(repo) -> None:
    _assert_reaches_roadmap(_fire(repo, {"ask": "add the widget", "source": "pm"}))


def test_presized_roadmap_sizing_with_brief_embeds_the_stage_and_does_not_halt(repo) -> None:
    _put_sizing(repo)
    script = _fire(repo, {"sizing": REL, "brief": _BRIEF})
    _assert_reaches_roadmap(script)
    assert re.search(r"\.arm\s*===\s*'roadmap'\)?\s*\{\s*\w+\s*=\s*true;", script)
    assert gate(repo, REL).halt is None


def test_presized_roadmap_sizing_without_brief_embeds_the_stage_and_does_not_halt(repo) -> None:
    _put_sizing(repo)
    script = _fire(repo, {"sizing": REL})
    assert not any(text in script for text in _OLD_HALTS)
    assert gate(repo, REL).halt is None


@pytest.mark.parametrize("engine", ["XL", "XXL"])
def test_gate_halts_on_em_size_m_against_an_engine_xl_or_xxl_naming_both(repo, engine) -> None:
    _put_sizing(repo, tshirt=engine)
    halt = gate(repo, REL, em_size="M").halt
    assert halt["kind"] == HALT_MISALIGNED
    assert "M" in halt["reason"] and engine in halt["reason"]


def test_hook_carries_em_size_into_the_composed_script(repo) -> None:
    script = _fire(repo, {"ask": "add the widget", "source": "pm", "em_size": "M"})
    assert re.search(r'"?em_size"?:\s*"M"', script)


def test_em_size_of_l_or_above_does_not_halt_on_misalignment(repo) -> None:
    _put_sizing(repo)
    assert gate(repo, REL, em_size="L").halt is None
    assert gate(repo, REL, em_size="XXL").halt is None


def test_em_size_m_against_a_smaller_engine_size_does_not_halt_on_misalignment(repo) -> None:
    _put_sizing(repo, tshirt="M", route="plan")
    assert (gate(repo, REL, em_size="M").halt or {}).get("kind") != HALT_MISALIGNED


def test_no_em_size_against_xxl_halts_nothing_terminal_at_sizing(repo) -> None:
    script = _fire(repo, {"ask": "add the widget", "source": "pm"})
    assert ", em_size: " not in script and '"em_size"' not in script
    assert "apm_xl_exit" not in script
    for mode in ("pm", "ceo", "hands-on"):
        _put_sizing(repo, tshirt="XL", route="pm-decision", mode=mode)
        reply = gate(repo, REL)
        assert (reply.halt or {}).get("kind") != HALT_ROOM, (mode, reply.halt)
        assert yaml.safe_load((repo / REL).read_text(encoding="utf-8"))["xl_exit"] == "accept_multi_session", mode
    _put_sizing(repo)
    assert gate(repo, REL).halt is None


def test_an_em_size_outside_the_size_set_is_refused_by_the_hook(repo) -> None:
    hso = mod.evaluate(_payload(repo, {"ask": "add the widget", "source": "pm", "em_size": "HUGE"}))["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "em_size" in hso["permissionDecisionReason"]


def test_hook_and_op_reach_one_gate_function(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import _engine_ask_gates as gates

    seen = []
    real = gates.submit_ask
    monkeypatch.setattr(gates, "submit_ask", lambda **kw: seen.append(kw) or real(**kw))
    out = mod._handler({"tool_name": "Workflow", **{k: v for k, v in _payload(repo, {"ask": "add the widget", "source": "pm"}).items() if k != "tool_name"}})
    assert out["hookSpecificOutput"].get("updatedInput"), out
    assert [(k["ask"], k["ask_source"], k["caller"]) for k in seen] == [("add the widget", "pm", "hook")]


def test_hook_adapter_envelope_matches_direct_evaluate(repo) -> None:
    payload = _payload(repo, {"ask": "add the widget", "source": "pm"})
    via = mod._through_shared_gates(payload)["hookSpecificOutput"]
    direct = mod.evaluate(_payload(repo, {"ask": "add the gadget", "source": "pm"}))["hookSpecificOutput"]
    assert via["permissionDecision"] == direct["permissionDecision"] == "allow"


def test_hook_adapter_still_refuses_what_the_gates_refuse(repo) -> None:
    out = mod._handler(_payload(repo, {"ask": "add the widget", "source": "pm", "em_size": "HUGE"}))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "em_size" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_hook_adapter_runs_a_shape_the_op_refuses_through_evaluate(repo) -> None:
    payload = _payload(repo, {"ask": "add the widget", "source": "pm", "sizing": REL})  # both: submit_ask refuses bad-request
    out = mod._handler(payload)
    direct = mod.evaluate(payload)
    assert out["hookSpecificOutput"]["permissionDecision"] == direct["hookSpecificOutput"]["permissionDecision"]
