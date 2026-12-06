"""The EM's submission of an ask is the running Workflow: `hooks.submit_engine_ask` turns a
`Workflow({name: "coordinator:engine-ask", args})` call into allow + a rewrite to the emitted
script, and the main loop's `Agent(sizing-scout)` is denied naming that call."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from coordinator_core import launch_records, warp_fire, warp_live
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit import run_token

pytestmark = pytest.mark.complete


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return root


def _payload(root: Path, args, **extra) -> dict:
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": args},
        "session_id": "sess-1",
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }
    payload.update(extra)
    return payload


class _Emit:
    """Stands in for `dispatch.emit`: records params, writes a script, mints the run token."""

    def __init__(self, fire_args=None, raises=None) -> None:
        self.calls: list = []
        self.fire_args = fire_args if fire_args is not None else {"repoRoot": "/r"}
        self.raises = raises

    def __call__(self, params: dict, root: Path) -> dict:
        self.calls.append((params, root))
        if self.raises:
            raise self.raises
        run_id = "ask-20261013T000000-abcdef"
        script = root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("export const meta = {}\n", encoding="utf-8")
        self.script = str(script)
        self.token = run_token.mint(
            root, run_id, str(script), session_id=params.get("session_id"),
            sizing_rel=params.get("sizing_path"),
        )
        return {"ok": True, "path": str(script), "run_id": run_id, "fire_args": self.fire_args}


def _hso(env: dict) -> dict:
    return env.get("hookSpecificOutput") or {}


@pytest.fixture(autouse=True)
def _local_venue(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _first_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unmarked asks default to pm unless a test sets the session past its first turn."""
    monkeypatch.setattr(mod, "_is_first_turn", lambda _payload: True)


def test_submit_call_is_what_every_guard_names() -> None:
    call = warp_fire.fire_command()
    assert call.startswith('Workflow({name: "coordinator:engine-ask", args: {"ask": ')
    assert 'args: {"sizing": "state/sizings/x.yaml"}' in warp_fire.fire_command("state/sizings/x.yaml")
    assert warp_fire.fire_command() in warp_fire.fire_step()
    assert warp_fire.is_submit_name("coordinator:engine-ask")
    assert warp_fire.is_submit_name("engine-ask")
    assert not warp_fire.is_submit_name("coordinator:plan-blitz")


def test_minted_step_names_the_fire_not_the_submit() -> None:
    text = warp_fire.minted_step("state/warp/x/run.js")
    assert "state/warp/x/run.js" in text and "workflow.fire" in text
    assert "Keep this mint staged during a Group EM hold" in text
    assert "After admission, fire its deferred script" in text
    assert "do not call engine_ask.submit again" in text
    assert warp_fire.fire_command() not in text
    assert warp_fire.fire_command() in warp_fire.fire_step()


def test_other_workflow_calls_pass_untouched(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    for tool_input in ({"scriptPath": str(root / "x.mjs")}, {"name": "coordinator:plan-blitz"}, {"script": "x"}):
        payload = _payload(root, None)
        payload["tool_input"] = tool_input
        assert mod.evaluate(payload, emit=emit) == {}
    assert emit.calls == []


def test_raw_ask_becomes_the_fired_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    ask = "Make X do Y.\n  Keep  the spacing — verbatim."
    out = mod.evaluate(_payload(root, {"ask": ask}), emit=emit)

    hso = _hso(out)
    assert hso["permissionDecision"] == "allow"
    assert hso["updatedInput"] == {
        "scriptPath": str(root / "scratch" / "warp" / "ask-20261013T000000-abcdef.workflow.mjs"),
        "args": {"repoRoot": "/r"},
    }
    assert "one wake" in hso["additionalContext"]
    params, called_root = emit.calls[0]
    assert params == {"session_id": "sess-1", "ask": ask, "ask_source": "pm"}
    assert called_root == root
    record = json.loads((root / "scratch" / "warp" / "ask-20261013T000000-abcdef" / "submission.json").read_text())
    assert record["session_id"] == "sess-1" and record["sizing_rel"] is None


def test_a_refire_echoes_the_revisions_it_carries(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    def emit(params, root_):
        out = _Emit()(params, root_)
        out["revisions_inherited"] = [
            {"id": "R4", "first_line": "cover Windows"},
            {"id": "R5", "first_line": "keep it XS"},
        ]
        return out

    ctx = _hso(mod.evaluate(_payload(root, {"ask": "a"}), emit=emit))["additionalContext"]
    assert "Carries revisions: R4 (cover Windows); R5 (keep it XS)." in ctx

    plain = _hso(mod.evaluate(_payload(root, {"ask": "b"}, tool_use_id="t2"), emit=_Emit()))["additionalContext"]
    assert "Carries revisions" not in plain


def test_a_refire_names_carried_notes_as_em_notes(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    def emit(params, root_):
        out = _Emit()(params, root_)
        out["revisions_inherited"] = [
            {"id": "R4", "first_line": "cover Windows", "kind": "revision"},
            {"id": "N1", "first_line": "prefer sqlite", "kind": "note"},
        ]
        return out

    ctx = _hso(mod.evaluate(_payload(root, {"ask": "a"}), emit=emit))["additionalContext"]
    assert "Carries revisions: R4 (cover Windows); N1 (EM note: prefer sqlite)." in ctx


def test_handler_turns_an_evaluate_crash_into_a_named_deny(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(payload):
        raise RuntimeError("kaput")

    monkeypatch.setattr(mod, "evaluate", boom)
    out = mod._handler({"tool_name": "Workflow", "tool_input": {}})
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "RuntimeError: kaput" in hso["additionalContext"]


def test_the_allow_reason_carries_the_workflow_revise_call_shape(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    ctx = _hso(mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit()))["additionalContext"]
    assert (
        "coordinator-invoke workflow.revise "
        '\'{"run_id": "ask-20261013T000000-abcdef", "verbatim": "<requirement>"}\''
    ) in ctx


def test_a_research_sizing_takes_the_research_route(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sizing = root / "state" / "sizings" / "x.yaml"
    sizing.parent.mkdir(parents=True)
    sizing.write_text("research:\n  question: q\n", encoding="utf-8")
    (root / "ctx.md").write_text("c\n", encoding="utf-8")
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/x.yaml", "context": ["ctx.md"]}), emit=emit)

    assert _hso(out)["permissionDecision"] == "allow"
    params, _ = emit.calls[0]
    assert params["from_sizing"] == "state/sizings/x.yaml" and params["context"]
    assert "ask" not in params and "sizing_path" not in params

    refused = mod.evaluate(
        _payload(root, {"sizing": "state/sizings/x.yaml", "brief": "b"}, tool_use_id="t2"), emit=_Emit()
    )
    assert _hso(refused)["permissionDecision"] == "deny"
    assert "research sizing takes no brief" in _hso(refused)["permissionDecisionReason"]


def test_an_empty_research_block_or_unreadable_sizing_keeps_the_plan_chain(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sizing = root / "state" / "sizings" / "y.yaml"
    sizing.parent.mkdir(parents=True)
    sizing.write_text("research: {}\n", encoding="utf-8")
    for rel in ("state/sizings/y.yaml", "state/sizings/missing.yaml"):
        emit = _Emit()
        mod.evaluate(_payload(root, {"sizing": rel}, tool_use_id=rel), emit=emit)
        params, _ = emit.calls[0]
        assert params["sizing_path"] == rel and "from_sizing" not in params


def test_bare_string_args_is_the_ask(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, "the ask"), emit=emit)
    assert emit.calls[0][0]["ask"] == "the ask"


def test_sizing_submission_routes_the_sizing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit(fire_args={})
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=emit)
    assert emit.calls[0][0] == {"session_id": "sess-1", "ask": True, "sizing_path": "state/sizings/a.yaml"}
    assert "args" not in _hso(out)["updatedInput"]


def test_sizing_submission_carries_its_writes(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit(fire_args={})
    mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml", "writes": ["tests/t.py"]}), emit=emit)
    assert emit.calls[0][0]["writes"] == ["tests/t.py"]


def _spawn(tmp_path: Path, name: str, agent_id: str) -> Path:
    """A workflow spawn's transcript under <session>/subagents/workflows/<name>."""
    path = tmp_path / "sess-1" / "subagents" / "workflows" / name / f"agent-{agent_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def _launch_record(tmp_path: Path, monkeypatch, script: str, wf_dir: Path, task: str) -> None:
    launches = tmp_path / "launches"
    launches.mkdir(exist_ok=True)
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: launches)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda _name="": launches)
    Path(launch_records.record_path(str(launches), "sess-1", task)).write_text(
        json.dumps({"scriptPath": script, "transcript_dir": str(wf_dir), "fired_at": 1.0}), encoding="utf-8"
    )


def _agent_write(dispatch, root: Path, tmp_path: Path, agent_id: str, path: str = "pkg/mod.py"):
    return dispatch.op({"tool_name": "Edit", "agent_id": agent_id, "session_id": "sess-1", "cwd": str(root),
                        "transcript_path": str(tmp_path / "sess-1.jsonl"),
                        "tool_input": {"file_path": str(root / path), "old_string": "a", "new_string": "b"}})


def test_size_stage_subagent_cannot_write_product_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import nudge_em_code_dispatch as dispatch

    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "fix detect()"}), emit=emit)
    spawn = _spawn(tmp_path, "wf_run", "a1")
    _launch_record(tmp_path, monkeypatch, emit.script, spawn.parent, "t1")

    def write(path):
        return _agent_write(dispatch, root, tmp_path, "a1", path)

    assert write("pkg/mod.py")["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "Advisory" in write("pkg/mod.py")["hookSpecificOutput"]["additionalContext"]
    assert "Advisory" in write("scratch/probe.py")["hookSpecificOutput"]["additionalContext"]
    assert write("DELIVERY.md") is None
    run_token.bind_sizing(root, "ask-20261013T000000-abcdef", "state/sizings/a.yaml")
    assert write("pkg/mod.py") is None


def test_a_second_live_run_is_never_denied_by_the_size_stage_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import nudge_em_code_dispatch as dispatch

    root = _repo(tmp_path)
    run_a, run_b = "ask-20261013T000000-aaaaaa", "ask-20261013T000001-bbbbbb"
    agent_a, agent_b = "a1", "b1"
    for run_id, agent_id, wf in ((run_a, agent_a, "wf_a"), (run_b, agent_b, "wf_b")):
        script = root / "scratch" / f"{run_id}.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("export const meta = {}\n", encoding="utf-8")
        run_token.mint(root, run_id, str(script), session_id="sess-1")
        spawn = _spawn(tmp_path, wf, agent_id)
        _launch_record(tmp_path, monkeypatch, str(script), spawn.parent, run_id[-6:])

    def write(agent_id):
        return _agent_write(dispatch, root, tmp_path, agent_id)

    run_token.bind_sizing(root, run_b, "state/sizings/b.yaml")
    assert write(agent_b) is None
    assert write(agent_a)["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "Advisory" in write(agent_a)["hookSpecificOutput"]["additionalContext"]


def test_remote_venue_carries_the_cross_repo_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a"}), emit=emit)
    assert emit.calls[0][0]["cross_repo_approved"] is True


def test_local_cross_repo_approval_rides_in_args(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a"}), emit=emit)
    assert "cross_repo_approved" not in emit.calls[0][0]
    mod.evaluate(_payload(root, {"ask": "a", "cross_repo_approved": True}), emit=emit)
    assert emit.calls[1][0]["cross_repo_approved"] is True


def test_repo_arg_selects_the_repo_from_a_non_repo_cwd(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a", "repo": str(root)}, cwd=str(outside)), emit=emit)
    assert emit.calls[0][1] == root


@pytest.mark.parametrize(
    "args, cwd_inside, needle",
    [
        ({}, True, "Submit exactly one of"),
        ({"ask": "a", "sizing": "s.yaml"}, True, "Submit exactly one of"),
        ({"ask": "a", "asks": [{"ask": "b"}]}, True, "Submit exactly one of"),
        ({"asks": [{"ask": "a"}, {"ask": "b"}], "brief": "x"}, True, "rides one run"),
        ({"asks": [{"ask": "a"}, {"ask": "b", "source": "peer"}]}, True, "asks[1].source must be one of"),
        ({"asks": []}, True, "non-empty list"),
        ({"asks": [{"ask": " "}]}, True, "carries no ask text"),
        ({"asks": [{"ask": "a", "writes": "x"}, {"ask": "b"}]}, True, "writes must be a list"),
        ({"ask": "   "}, True, "Submit exactly one of"),
        ({"ask": "a"}, False, "in no git repo"),
    ],
)
def test_malformed_submissions_deny_with_the_shape(tmp_path: Path, args, cwd_inside, needle) -> None:
    root = _repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    emit = _Emit()
    out = mod.evaluate(_payload(root, args, cwd=str(root if cwd_inside else outside)), emit=emit)
    hso = _hso(out)
    assert hso["permissionDecision"] == "deny"
    assert needle in hso["permissionDecisionReason"]
    assert "coordinator:engine-ask" in hso["permissionDecisionReason"]
    assert emit.calls == []


def test_engine_refusal_is_the_deny_reason(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=_Emit(raises=ValueError("sizing not accepted")))
    hso = _hso(out)
    assert hso["permissionDecision"] == "deny"
    assert "sizing not accepted" in hso["permissionDecisionReason"]


def _foreign_refusal(root: Path) -> Exception:
    from coordinator_core.ops.dispatch_emit.op import ForeignEmissionError

    target = root / "state" / "warp" / ("ask-20261016T200022-" + "x" * 150 + ".workflow.mjs")
    return ForeignEmissionError(
        f"{target} already holds a DIFFERENT emission (mtime 2026-10-16T20:00:22, 1234 bytes). "
        "Coordinate with that session, name a different output_path, or pass force=true deliberately."
    )


def test_foreign_emission_refusal_reaches_the_deny_whole(tmp_path: Path) -> None:
    # Pins hook pass-through only (no hook-side cap exists); the length bound is test_op's.
    root = _repo(tmp_path)
    exc = _foreign_refusal(root)
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=_Emit(raises=exc))
    hso = _hso(out)
    assert hso["permissionDecision"] == "deny"
    assert str(exc) in hso["permissionDecisionReason"]
    assert hso["permissionDecisionReason"].count("pass force=true deliberately.") == 1


def test_the_op_door_returns_the_whole_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_profile

    root = _repo(tmp_path)
    exc = _foreign_refusal(root)
    monkeypatch.setattr(mod, "_default_emit", _Emit(raises=exc))
    monkeypatch.setattr(machine_profile, "apply_guard_level", lambda _name, env, **_kw: env)
    out = mod._handler({"payload": _payload(root, {"sizing": "state/sizings/a.yaml"})})
    assert str(exc) in _hso(out)["permissionDecisionReason"]


def test_the_transport_shaping_keeps_the_whole_refusal(tmp_path: Path) -> None:
    from coordinator_core.warm import hook_http

    root = _repo(tmp_path)
    exc = _foreign_refusal(root)
    env = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=_Emit(raises=exc))
    body = hook_http._decision_to_response("PreToolUse", env)
    assert str(exc) in body["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_refusal_longer_than_any_cap_keeps_its_tail_through_every_door(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_profile
    from coordinator_core.ops.dispatch_emit.op import ForeignEmissionError
    from coordinator_core.warm import hook_http

    tail = "TAIL-TOKEN-7f3a9c"
    root = _repo(tmp_path)
    exc = ForeignEmissionError("x" * 2500 + " " + tail)
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=_Emit(raises=exc))
    assert tail in _hso(out)["permissionDecisionReason"]
    assert tail in hook_http._decision_to_response("PreToolUse", out)["hookSpecificOutput"]["permissionDecisionReason"]
    monkeypatch.setattr(mod, "_default_emit", _Emit(raises=exc))
    monkeypatch.setattr(machine_profile, "apply_guard_level", lambda _name, env, **_kw: env)
    handled = mod._handler({"payload": _payload(root, {"sizing": "state/sizings/a.yaml"})})
    assert tail in _hso(handled)["permissionDecisionReason"]


def test_a_redirected_emit_leads_the_allow_context_with_the_redirect(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY

    root = _repo(tmp_path)

    class _Redirected(_Emit):
        def __call__(self, params, root):
            result = super().__call__(params, root)
            result[OUTPUT_PATH_REDIRECT_KEY] = {
                "from": "state/warp/ask-old.workflow.mjs",
                "to": "state/warp/ask-new.workflow.mjs",
                "halted_run": "ask-old",
                "prior_session": "sess-dead",
                "reason": "emitter-gone",
            }
            return result

    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=_Redirected())
    context = _hso(out)["additionalContext"]
    lead = "Halted run ask-old belonged to sess-dead (emitter-gone); emitted fresh at state/warp/ask-new.workflow.mjs. "
    assert context.index(lead) < context.index("Submitted to the engine")
    plain = mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    assert "Halted run" not in _hso(plain)["additionalContext"]


def test_a_subagent_cannot_submit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "a"}, agent_id="abc"), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny"
    assert emit.calls == []


def test_second_submission_of_a_live_sizing_is_denied(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    first = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=emit)
    assert _hso(first)["permissionDecision"] == "allow"
    second = mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=emit)
    hso = _hso(second)
    assert hso["permissionDecision"] == "deny"
    assert "ask-20261013T000000-abcdef is already working state/sizings/a.yaml" in hso["permissionDecisionReason"]
    assert len(emit.calls) == 1


_SPENT_SIZING = "state/sizings/2026-10-01-gate.yaml"
_SPENT_RUN = "warp-2026-10-01-gate-20261027T142436-989a2d"


def _halted_run(root: Path, *, token_spent: bool) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_gate import TOKEN_SPENT_FILE
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker

    rd = root / "state" / "warp" / _SPENT_RUN
    write_halt_marker(rd, halted="refusal", sizing_rel=_SPENT_SIZING)
    if token_spent:
        (rd / TOKEN_SPENT_FILE).write_text("{}\n", encoding="utf-8")
    return rd


def test_a_sizing_submission_retires_the_halted_run_whose_token_is_spent(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halted_run import halted_run_for

    root = _repo(tmp_path)
    _halted_run(root, token_spent=True)
    assert halted_run_for(root, _SPENT_SIZING) == _SPENT_RUN
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"sizing": _SPENT_SIZING}), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    assert halted_run_for(root, _SPENT_SIZING) is None
    assert len(emit.calls) == 1


def test_a_sizing_submission_leaves_a_halted_run_with_a_live_token_resumable(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halted_run import halted_run_for

    root = _repo(tmp_path)
    rd = _halted_run(root, token_spent=False)
    before = (rd / "halted.json").read_bytes()
    out = mod.evaluate(_payload(root, {"sizing": _SPENT_SIZING}), emit=_Emit())
    assert _hso(out)["permissionDecision"] == "allow"
    assert halted_run_for(root, _SPENT_SIZING) == _SPENT_RUN
    assert (rd / "halted.json").read_bytes() == before


def test_a_sizing_submission_with_no_halted_run_touches_no_run_state(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    out = mod.evaluate(_payload(root, {"sizing": _SPENT_SIZING}), emit=_Emit())
    assert _hso(out)["permissionDecision"] == "allow"
    assert not (root / "state" / "warp").exists()


def _tokens(root: Path) -> list:
    return [r["run_id"] for r in warp_live._token_records(root)]


def _result_line(tool_use_id: str) -> str:
    return json.dumps(
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id}]}}
    ) + "\n"


def test_a_resubmit_after_a_refused_call_emits_anew_and_leaves_one_token(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    sizing = {"sizing": "state/sizings/a.yaml"}
    assert _hso(mod.evaluate(_payload(root, sizing, tool_use_id="tu1"), emit=emit))["permissionDecision"] == "allow"
    (root / "transcript.jsonl").write_text(_result_line("tu1"), encoding="utf-8")
    second = mod.evaluate(_payload(root, sizing, tool_use_id="tu2"), emit=emit)
    assert _hso(second)["permissionDecision"] == "allow"
    assert len(emit.calls) == 2
    assert _tokens(root) == ["ask-20261013T000000-abcdef"]


def test_a_resubmit_while_the_first_call_has_no_result_is_denied(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    sizing = {"sizing": "state/sizings/a.yaml"}
    mod.evaluate(_payload(root, sizing, tool_use_id="tu1"), emit=emit)
    (root / "transcript.jsonl").write_text('{"type":"assistant"}\n', encoding="utf-8")
    second = mod.evaluate(_payload(root, sizing, tool_use_id="tu2"), emit=emit)
    assert _hso(second)["permissionDecision"] == "deny"
    assert len(emit.calls) == 1
    assert _tokens(root) == ["ask-20261013T000000-abcdef"]


def test_a_run_with_a_launch_record_is_never_unlaunched_even_after_a_result(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    emit = _Emit()
    sizing = {"sizing": "state/sizings/a.yaml"}
    mod.evaluate(_payload(root, sizing, tool_use_id="tu1"), emit=emit)
    script = str(root / "scratch" / "warp" / "ask-20261013T000000-abcdef.workflow.mjs")
    _launch(scratch, "sess-1", "w1", script)
    (root / "transcript.jsonl").write_text(_result_line("tu1"), encoding="utf-8")
    assert warp_live.unlaunched_run_for_sizing(root, "state/sizings/a.yaml", "sess-1", tmpdir=str(scratch)) is None


def _scout_payload(root: Path, subagent_type: str | None = "coordinator:sizing-scout", **extra) -> dict:
    tool_input = {"prompt": "size"}
    if subagent_type is not None:
        tool_input["subagent_type"] = subagent_type
    payload = {
        "tool_name": "Agent",
        "tool_input": tool_input,
        "session_id": "sess-1",
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }
    payload.update(extra)
    return payload


def test_sizing_scout_is_denied_with_no_live_run_rerouting_to_the_sizing_skill_not_workflow(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    out = mod.sizing_scout_deny(_scout_payload(root))
    assert _hso(out)["permissionDecision"] == "allow"
    reason = _hso(out)["additionalContext"]
    assert "Skill(coordinator:sizing)" not in reason
    assert 'Workflow({name: "coordinator:engine-ask"' in reason
    bare = _scout_payload(root)
    del bare["session_id"]
    assert _hso(mod.sizing_scout_deny(bare))["permissionDecision"] == "allow"


def test_sizing_scout_with_a_live_run_names_the_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    out = mod.sizing_scout_deny(_scout_payload(root))
    assert _hso(out)["permissionDecision"] == "allow"
    assert "ask-20261013T000000-abcdef" in _hso(out)["additionalContext"]
    assert warp_fire.fire_command() not in _hso(out)["additionalContext"]
    padded = _scout_payload(root, " coordinator:sizing-scout ")
    assert _hso(mod.sizing_scout_deny(padded))["permissionDecision"] == "allow"
    other = mod.sizing_scout_deny(_scout_payload(root, session_id="other"))
    assert "ask-20261013T000000-abcdef" not in _hso(other)["additionalContext"]


def test_sizing_scout_deny_names_the_live_runs_actual_stage(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    stage_dir = root / "state" / "warp" / "ask-20261013T000000-abcdef"
    stage_dir.mkdir(parents=True)
    (stage_dir / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    reason = _hso(mod.sizing_scout_deny(_scout_payload(root)))["additionalContext"]
    assert "in stage staged" in reason
    assert "already sizing" not in reason


def test_sizing_scout_deny_without_a_stage_file_claims_no_sizing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    reason = _hso(mod.sizing_scout_deny(_scout_payload(root)))["additionalContext"]
    assert "ask-20261013T000000-abcdef is live" in reason
    assert "sizing;" not in reason


def test_a_readonly_marked_brief_is_admitted_and_an_unmarked_or_embedded_one_is_denied(tmp_path: Path) -> None:
    from coordinator_core.hooks.sizing_scout_deny import READONLY_MARKER

    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    marked = _scout_payload(root)
    marked["tool_input"]["prompt"] = f"measure at base abc\n{READONLY_MARKER}\nwrite nothing"
    assert mod.sizing_scout_deny(marked) is None
    no_run = _scout_payload(_repo(tmp_path / "b"))
    no_run["tool_input"]["prompt"] = READONLY_MARKER
    assert mod.sizing_scout_deny(no_run) is None
    inline = _scout_payload(root)
    inline["tool_input"]["prompt"] = f"please do not use {READONLY_MARKER} here"
    assert _hso(mod.sizing_scout_deny(inline))["permissionDecision"] == "allow"
    assert _hso(mod.sizing_scout_deny(_scout_payload(root)))["permissionDecision"] == "allow"


def test_a_scout_payload_with_an_agent_id_is_not_denied_without_a_run(tmp_path: Path) -> None:
    assert mod.sizing_scout_deny(_scout_payload(_repo(tmp_path), agent_id="a1")) is None


def test_a_scout_payload_with_an_agent_id_is_not_denied_with_a_run_live(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    assert mod.sizing_scout_deny(_scout_payload(root, agent_id="a1")) is None


def test_a_non_scout_agent_payload_reads_no_launch_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())

    def _boom(*a, **k):
        raise AssertionError("launch-record dir listed")

    monkeypatch.setattr(warp_live, "_launch_dirs", _boom)
    assert mod.sizing_scout_deny(_scout_payload(root, "coordinator:executor")) is None
    assert mod.sizing_scout_deny(_scout_payload(root, None)) is None


def test_agent_leg_carries_the_sizing_scout_deny(tmp_path: Path) -> None:
    from coordinator_core.hooks import block_unenumerated_agent_type

    root = _repo(tmp_path)
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    out = block_unenumerated_agent_type.check(_scout_payload(root))
    assert _hso(out)["permissionDecision"] == "allow"
    assert "ask-20261013T000000-abcdef" in _hso(out)["additionalContext"]


def test_engine_emitted_no_run_consumes_the_token(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    def emit(params, repo_root):
        run_token.mint(repo_root, "ask-x", str(repo_root / "s.mjs"), session_id=params["session_id"],
                       sizing_rel=None)
        return {"ok": False, "run_id": "ask-x", "findings": "nothing to emit"}

    out = mod.evaluate(_payload(root, {"ask": "a"}), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny"
    assert "The engine emitted no run" in _hso(out)["permissionDecisionReason"]
    assert warp_live.live_run_for_session(root, "sess-1", tmpdir=str(tmp_path)) is None
    record = run_token._record_path(root, "ask-x")
    assert record is None or not record.exists()


def test_non_repo_cwd_refusal_shows_the_repo_argument_shape(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    out = mod.evaluate(_payload(_repo(tmp_path), {"ask": "a"}, cwd=str(outside)), emit=_Emit())
    assert 'repo: "<abs path>"' in _hso(out)["permissionDecisionReason"]


def test_a_bare_registered_repo_name_resolves_and_others_keep_their_behaviour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_resolver

    root = _repo(tmp_path)
    reg = {"repos.agent_klabauter": str(root)}
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: reg.get(key))
    assert mod._registry_repo("agent-klabauter") == (str(root), None)
    assert mod._registry_repo("repos.agent_klabauter") == (str(root), None)
    assert mod._registry_repo(str(root)) == (str(root), None)
    assert mod._registry_repo("unregistered-name") == ("unregistered-name", None)
    assert "no registry key" in mod._registry_repo("repos.nope")[1]
    emit = _Emit()
    outside = tmp_path / "outside"
    outside.mkdir()
    mod.evaluate(_payload(root, {"ask": "a", "repo": "agent-klabauter"}, cwd=str(outside)), emit=emit)
    assert emit.calls[0][1] == root


def test_a_repo_argument_that_is_not_a_repo_is_refused_naming_it(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    bad = tmp_path / "not-a-repo"
    bad.mkdir()
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "a", "repo": str(bad)}), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny"
    assert str(bad) in _hso(out)["permissionDecisionReason"]
    assert emit.calls == []


@pytest.mark.parametrize("source", ["pm", "relayed"])
def test_a_direct_codex_submit_carries_its_stated_source_to_the_emit(tmp_path: Path, source: str) -> None:
    from coordinator_core.hooks._engine_ask_gates import submit_ask

    root = _repo(tmp_path)
    emit = _Emit()
    seen: list = []

    def evaluate(payload: dict) -> dict:
        seen.append(payload)
        return mod.evaluate(payload, emit=emit)

    submit_ask(
        ask="a", ask_source=source, session_id="sess-1", caller="codex-em", cwd=str(root), evaluate=evaluate,
    )
    assert seen[0]["tool_input"]["args"]["source"] == source
    assert emit.calls[0][0]["ask_source"] == source


def test_relayed_source_forwards_ask_source(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a", "source": "relayed"}), emit=emit)
    assert emit.calls[0][0]["ask_source"] == "relayed"
    mod.evaluate(_payload(root, {"ask": "a", "source": "pm"}), emit=emit)
    assert emit.calls[1][0]["ask_source"] == "pm"


def test_an_unmarked_first_turn_ask_defaults_to_pm_and_says_so(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "a"}), emit=emit)
    assert emit.calls[0][0]["ask_source"] == "pm"
    assert "defaulted to source pm" in _hso(out)["additionalContext"]
    assert _hso(mod.evaluate(_payload(root, "bare", tool_use_id="t2"), emit=_Emit()))["permissionDecision"] == "allow"


def test_an_unmarked_later_turn_ask_runs_as_relayed_with_one_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_is_first_turn", lambda _payload: False)
    root = _repo(tmp_path)
    emit = _Emit()
    for i, args in enumerate(({"ask": "a"}, "bare", {"asks": [{"ask": "a"}]})):
        out = mod.evaluate(_payload(root, args, tool_use_id=f"t{i}"), emit=emit)
        assert _hso(out)["permissionDecision"] == "allow"
        assert _hso(out)["additionalContext"].count("Warning: unmarked ask ran as source relayed") == 1
        assert "context: [...]" in _hso(out)["additionalContext"]
    assert [c[0]["ask_source"] for c in emit.calls] == ["relayed"] * 3


def test_a_marked_ask_is_forwarded_verbatim_on_any_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_is_first_turn", lambda _payload: False)
    root = _repo(tmp_path)
    emit = _Emit()
    for source in ("relayed", "pm"):
        out = mod.evaluate(_payload(root, {"ask": "a", "source": source}), emit=emit)
        assert _hso(out)["permissionDecision"] == "allow"
        assert "Unmarked" not in _hso(out)["additionalContext"]
    assert [c[0]["ask_source"] for c in emit.calls] == ["relayed", "pm"]


def _transcript(tmp_path, *records) -> dict:
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return {"transcript_path": str(path)}


def test_first_turn_reads_human_turns_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    human = {"type": "user", "message": {"content": "hi"}}
    result = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "x"}]}}
    meta = {"type": "user", "isMeta": True, "message": {"content": "m"}}
    assistant = {"type": "assistant"}
    assert mod._is_first_turn(_transcript(tmp_path, meta, human, assistant, result)) is True
    assert mod._is_first_turn(_transcript(tmp_path, human, assistant, human)) is False
    assert mod._is_first_turn(_transcript(tmp_path)) is False
    assert mod._is_first_turn({"transcript_path": str(tmp_path / "missing.jsonl")}) is False
    assert mod._is_first_turn({}) is False


def test_peer_delivery_is_not_a_human_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    wrapper = '<cross-session-message from="uds:/x.sock" from-name="peer">do it</cross-session-message>'
    peer = {"type": "user", "message": {"content": wrapper}}
    peer_blocks = {"type": "user", "message": {"content": [{"type": "text", "text": wrapper}]}}
    human = {"type": "user", "message": {"content": "hi"}}
    assistant = {"type": "assistant"}
    assert mod._is_first_turn(_transcript(tmp_path, peer)) is False
    assert mod._is_first_turn(_transcript(tmp_path, peer_blocks)) is False
    assert mod._is_first_turn(_transcript(tmp_path, peer, assistant, human)) is True
    assert mod._is_first_turn(_transcript(tmp_path, human)) is True


def test_unmarked_ask_after_peer_first_turn_defaults_relayed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    wrapper = '<cross-session-message from="uds:/x.sock" from-name="peer">do it</cross-session-message>'
    human = {"type": "user", "message": {"content": "typed"}}
    root = _repo(tmp_path)
    emit = _Emit()
    tp = _transcript(tmp_path, {"type": "user", "message": {"content": wrapper}})
    out = mod.evaluate(_payload(root, {"ask": "a"}, **tp), emit=emit)
    assert emit.calls[0][0]["ask_source"] == "relayed"
    assert "Warning: unmarked ask ran as source relayed" in _hso(out)["additionalContext"]
    tp = _transcript(tmp_path, human)
    mod.evaluate(_payload(root, {"ask": "a"}, tool_use_id="t2", **tp), emit=emit)
    assert emit.calls[1][0]["ask_source"] == "pm"


def test_a_derived_relayed_run_is_named_in_the_allow_reason(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    chosen = _hso(mod.evaluate(_payload(root, {"ask": "a", "source": "relayed"}, tool_use_id="t2"), emit=_Emit()))
    assert "Unmarked" not in chosen["additionalContext"]
    pm = _hso(mod.evaluate(_payload(root, {"ask": "a", "source": "pm"}, tool_use_id="t3"), emit=_Emit()))
    assert "Unmarked" not in pm["additionalContext"]
    assert "unverified" not in pm["additionalContext"]


def test_an_unverifiable_pm_marking_is_flagged_in_the_allow_reason(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    def unverifiable(params, root_):
        return {**_Emit()(params, root_), "ask_source": "pm", "pm_verification": "unverifiable"}

    out = _hso(mod.evaluate(_payload(root, {"ask": "a", "source": "pm"}), emit=unverifiable))["additionalContext"]
    assert "source pm is unverified: no session turn log resolved." in out
    assert "Unmarked" not in out


def test_a_redirected_root_passes_the_sessions_own_repo(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    other = _repo(tmp_path / "other")
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a", "repo": str(other), "cross_repo_approved": True}), emit=emit)
    params, called_root = emit.calls[0]
    assert called_root.resolve() == other.resolve()
    assert Path(params["session_root"]).resolve() == root.resolve()

    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    mod.evaluate(
        _payload(root, {**_asks("a", "b"), "repo": str(other), "cross_repo_approved": True}),
        emit=_Emit(), fanout=fan,
    )
    assert Path(fan.calls[0][0]["session_root"]).resolve() == root.resolve()


def test_a_relayed_ask_is_admitted_with_no_pm_turn_check_of_its_own(tmp_path: Path) -> None:
    emit = _Emit()
    out = mod.evaluate(_payload(_repo(tmp_path), {"ask": "a", "source": "relayed"}), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    assert emit.calls[0][0]["ask_source"] == "relayed"


def test_an_engine_refusal_still_denies_with_its_own_text(tmp_path: Path) -> None:
    out = mod.evaluate(
        _payload(_repo(tmp_path), {"ask": "a"}), emit=_Emit(raises=ValueError("boom")),
    )
    assert _hso(out)["permissionDecision"] == "deny"
    assert "boom" in _hso(out)["permissionDecisionReason"]


@pytest.mark.parametrize("items", [1, 2])
def test_a_baton_on_an_asks_submission_reaches_the_fanout_verbatim(tmp_path: Path, items: int) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")][:items])
    asks = [{"ask": "x", "source": "pm"}, {"ask": "y", "source": "pm"}][:items]
    out = mod.evaluate(_payload(root, {"asks": asks, "baton": " state/handoffs/b.md "}), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow"
    assert fan.calls[0][0]["baton"] == "state/handoffs/b.md"


def test_a_workflow_call_with_a_baton_reaches_the_real_fanout_and_stamps_the_ask_pm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from coordinator_core.ops import baton_pm_turns as PT
    from coordinator_core.ops.dispatch_emit import ask_fanout
    from coordinator_core.session_baton import store

    root = _repo(tmp_path)
    (tmp_path / "hub" / "origin-sid").mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    words = "please spin off blender-example-game-repo out of the guts of unreal-example-game-repo and own the Blender MCP"
    assert PT.append_turn(f"{words}. Also do other things.", session_id="origin-sid")["ok"]
    baton = root / "state" / "handoffs" / "spinoff.md"
    baton.parent.mkdir(parents=True)
    front = yaml.safe_dump({"handoff_id": "hnd-x", "kind": "spinoff", "origin_session": "origin-sid"})
    baton.write_text(f'---\n{front}---\nPM (verbatim): "{words}"\n', encoding="utf-8", newline="\n")
    seen: list = []

    def real_fanout(params: dict, root_: Path) -> dict:
        out = ask_fanout.fanout(params, root_)
        seen.append(out)
        return out

    args = {"asks": [{"ask": words, "source": "pm", "writes": ["a.py"]}], "baton": "state/handoffs/spinoff.md"}
    out = mod.evaluate(_payload(root, args), emit=_Emit(), fanout=real_fanout)
    assert seen and seen[0].get("exit_code", 0) == 0, seen
    assert _hso(out)["permissionDecision"] == "allow"
    doc = yaml.safe_load((root / seen[0]["ready"][0]["sizing"]).read_text(encoding="utf-8"))
    assert doc["pm_verbatims"][0]["text"] == words
    assert "relayed_text" not in doc["em_analysis"]

    seen.clear()
    args["asks"][0]["ask"] = "an invented instruction the PM never gave anyone"
    refused = _hso(mod.evaluate(_payload(root, args), emit=_Emit(), fanout=real_fanout))
    assert refused["permissionDecision"] == "deny"
    assert "holds no PM turn this session recorded" in refused["permissionDecisionReason"]


def test_a_baton_without_asks_or_not_a_path_is_refused_by_name(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    for args in ({"ask": "x", "baton": "b.md"}, {"asks": [{"ask": "x"}], "baton": 3}):
        reason = _hso(mod.evaluate(_payload(root, args), emit=_Emit(), fanout=_Fanout([])))["permissionDecisionReason"]
        assert "baton" in reason


def test_a_relayed_sender_reaches_the_fanout_and_must_be_a_string(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    args = {"asks": [{"ask": "x", "sender": "coordinator-content-repo-dc"}, {"ask": "y"}], "source": "relayed"}
    out = mod.evaluate(_payload(root, args), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow"
    assert fan.calls[0][0]["asks"][0]["sender"] == "coordinator-content-repo-dc"
    bad = {"asks": [{"ask": "x", "sender": 3}, {"ask": "y"}]}
    out = mod.evaluate(_payload(root, bad), emit=_Emit(), fanout=fan)
    assert "asks[0].sender must be a string" in _hso(out)["permissionDecisionReason"]


def test_a_single_ask_forwards_its_route_preference_to_the_emit(tmp_path: Path) -> None:
    emit = _Emit()
    args = {"ask": "add a thing", "route_preference": "roadmap", "em_rationale": "spans two workstreams"}
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    params = emit.calls[0][0]
    assert params["route_preference"] == "roadmap"
    assert params["em_rationale"] == "spans two workstreams"


def test_an_ask_with_no_preference_forwards_neither_key(tmp_path: Path) -> None:
    emit = _Emit()
    mod.evaluate(_payload(_repo(tmp_path), {"ask": "a"}), emit=emit)
    assert "route_preference" not in emit.calls[0][0] and "em_rationale" not in emit.calls[0][0]


def test_a_one_item_asks_collapse_carries_the_item_preference(tmp_path: Path) -> None:
    emit = _Emit()
    args = {"asks": [{"ask": "a", "route_preference": "goal", "em_rationale": "why"}]}
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit, fanout=_Fanout([]))
    assert _hso(out)["permissionDecision"] == "allow"
    assert emit.calls[0][0]["route_preference"] == "goal"
    assert emit.calls[0][0]["em_rationale"] == "why"


def test_a_multi_item_asks_forwards_each_items_preference_to_the_fanout(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    args = {"asks": [{"ask": "x", "route_preference": "plan", "em_rationale": "why"}, {"ask": "y"}]}
    out = mod.evaluate(_payload(root, args), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow"
    sent = fan.calls[0][0]["asks"]
    assert sent[0]["route_preference"] == "plan" and sent[0]["em_rationale"] == "why"
    assert "route_preference" not in sent[1]


@pytest.mark.parametrize(
    "args, needle",
    [
        ({"ask": "a", "route_preference": "shape"}, "route_preference"),
        ({"asks": [{"ask": "x"}, {"ask": "y", "route_preference": "shape"}]}, "asks[1].route_preference"),
        ({"asks": [{"ask": "x", "route_preference": "shape"}]}, "asks[0].route_preference"),
        ({"sizing": "state/sizings/a.yaml", "route_preference": "plan"}, "a sizing is already sized"),
        ({"sizing": "state/sizings/a.yaml", "em_rationale": "why"}, "a sizing is already sized"),
        ({"asks": [{"ask": "x"}, {"ask": "y"}], "route_preference": "plan"}, "each asks item"),
    ],
)
def test_an_invalid_or_misplaced_route_preference_is_denied(tmp_path: Path, args, needle) -> None:
    emit, fan = _Emit(), _Fanout([])
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit, fanout=fan)
    assert _hso(out)["permissionDecision"] == "deny"
    assert needle in _hso(out)["permissionDecisionReason"]
    assert emit.calls == [] and fan.calls == []


@pytest.mark.parametrize(
    "args, want_pref, want_why",
    [
        ({"ask": "a", "route_preference": "plan", "em_rationale": "why"}, "plan", "why"),
        ({"ask": "a", "route_preference": {"route_preference": "plan", "em_rationale": "why"}}, "plan", "why"),
        ({"ask": "a", "route_preference": {"preference": "Plan", "rationale": "why"}}, "plan", "why"),
        ({"ask": "a", "route_preference": {"route_preference": "plan", "em_rationale": "nested"},
          "em_rationale": "flat"}, "plan", "flat"),
        ({"ask": "a", "route_preference": " PLAN ", "em_rationale": "x" * 5000}, "plan", None),
        ({"ask": "a", "route_preference": "plan", "em_rationale": ["one", "two"]}, "plan", "one\ntwo"),
        ({"ask": "a", "route_preference": "plan", "em_rationale": {"k": "v"}}, "plan", '{"k": "v"}'),
        ({"ask": "a", "route_preference": "plan", "em_rationale": 3}, "plan", "3"),
        ({"ask": "a", "route_preference": "plan", "em_rationale": ""}, "plan", None),
        ({"ask": "a", "route_preference": "goal-setting"}, "goal", None),
        ({"ask": "a", "em_rationale": "why"}, None, "why"),
        ({"asks": [{"ask": "a", "route_preference": {"route_preference": "goal", "em_rationale": "why"}}]},
         "goal", "why"),
        ({"asks": [{"ask": "a", "em_rationale": "x" * 5000}]}, None, None),
    ],
)
def test_a_well_meant_first_call_is_never_refused_for_its_route_preference(tmp_path: Path, args, want_pref, want_why) -> None:
    emit = _Emit()
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit, fanout=_Fanout([]))
    assert _hso(out)["permissionDecision"] == "allow", _hso(out)
    params = emit.calls[0][0]
    assert params.get("route_preference") == want_pref
    got = params.get("em_rationale")
    if want_why is None and got is not None:
        assert 0 < len(got) <= 2000 and got.endswith("[truncated]")
    else:
        assert got == want_why


def test_a_multi_item_asks_normalises_each_items_rationale(tmp_path: Path) -> None:
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    args = {"asks": [{"ask": "x", "route_preference": {"route_preference": "plan", "em_rationale": "w"}},
                     {"ask": "y", "em_rationale": "z" * 3000}]}
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow", _hso(out)
    sent = fan.calls[0][0]["asks"]
    assert sent[0]["route_preference"] == "plan" and sent[0]["em_rationale"] == "w"
    assert len(sent[1]["em_rationale"]) <= 2000


def test_a_remaining_refusal_shows_a_valid_example_in_its_first_line(tmp_path: Path) -> None:
    out = mod.evaluate(_payload(_repo(tmp_path), {"ask": "a", "route_preference": "shape"}), emit=_Emit())
    first = _hso(out)["permissionDecisionReason"].splitlines()[0]
    assert "route_preference" in first and 'e.g. route_preference: "plan"' in first


def test_the_args_shape_names_the_route_preference_keys() -> None:
    assert "route_preference?" in mod._ARGS_SHAPE and "em_rationale?" in mod._ARGS_SHAPE


@pytest.mark.parametrize(
    "args, needle",
    [
        ({"ask": "a", "source": "peer"}, "'peer'"),
        ({"sizing": "state/sizings/a.yaml", "source": "peer"}, "'peer'"),
    ],
)
def test_a_bad_source_is_refused(tmp_path: Path, args, needle) -> None:
    emit = _Emit()
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny"
    assert needle in _hso(out)["permissionDecisionReason"]
    assert emit.calls == []


def test_a_valid_source_on_a_sizing_submission_is_admitted_and_dropped(tmp_path: Path) -> None:
    emit = _Emit()
    out = mod.evaluate(
        _payload(_repo(tmp_path), {"sizing": "state/sizings/a.yaml", "source": "relayed"}), emit=emit
    )
    assert _hso(out)["permissionDecision"] == "allow", _hso(out)
    assert "ask_source" not in emit.calls[0][0]


def test_op_door_answers_the_wrapped_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    monkeypatch.setattr(mod, "_default_emit", emit)
    out = mod._handler({"payload": _payload(root, {"ask": "a"})})
    hso = _hso(out)
    assert hso["permissionDecision"] == "allow"
    assert emit.calls == []  # a plain ask premints and defers its emit into the run
    run_id = re.search(r"run (ask-\S+?),", hso["permissionDecisionReason"]).group(1)
    assert run_token._record_path(root, run_id).is_file()  # the premint marker
    script = Path(hso["updatedInput"]["scriptPath"])
    body = script.read_text(encoding="utf-8")
    params_file = Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", body, re.M).group(1)))
    assert json.loads(params_file.read_text(encoding="utf-8"))["preminted_run_id"] == run_id  # the deferred emit adopts the minted id


# --- warp_live: liveness ends with the harness's terminal notification --------------------


def _launch(tmpdir: Path, session: str, task: str, script: str) -> None:
    Path(launch_records.record_path(str(tmpdir), session, task)).write_text(
        json.dumps({"run_id": "wf_1", "scriptPath": script, "fired_at": int(time.time())}), encoding="utf-8"
    )


def test_live_until_the_task_notification_lands(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    emit = _Emit()
    mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=emit)
    script = str(root / "scratch" / "warp" / "ask-20261013T000000-abcdef.workflow.mjs")
    _launch(scratch, "sess-1", "w1", script)
    transcript = root / "transcript.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")

    def live():
        return warp_live.live_run_for_sizing(root, "state/sizings/a.yaml", tmpdir=str(scratch))

    assert live() == "ask-20261013T000000-abcdef"
    transcript.write_text(
        transcript.read_text()
        + "<task-notification><task-id>w1</task-id><status>completed</status></task-notification>\n",
        encoding="utf-8",
    )
    assert live() is None


def test_an_unlaunched_emit_stops_counting_after_the_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=_Emit())
    assert warp_live.live_run_for_sizing(root, "state/sizings/a.yaml", tmpdir=str(scratch))
    later = time.time() + warp_live.UNLAUNCHED_GRACE_SECONDS + 5
    monkeypatch.setattr(warp_live.time, "time", lambda: later)
    assert warp_live.live_run_for_sizing(root, "state/sizings/a.yaml", tmpdir=str(scratch)) is None


def test_a_raw_ask_run_owns_no_sizing_but_is_live_for_its_session(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    mod.evaluate(_payload(root, {"ask": "a"}), emit=_Emit())
    sizing = root / "state" / "sizings" / "new.yaml"
    sizing.parent.mkdir(parents=True)
    sizing.write_text("status: sized\n", encoding="utf-8")
    rel = "state/sizings/new.yaml"
    assert warp_live.live_run_for_sizing(root, rel, session_id="sess-1", tmpdir=str(scratch)) is None
    assert warp_live.live_run_for_session(root, "sess-1", tmpdir=str(scratch))
    assert warp_live.live_run_for_session(root, "other", tmpdir=str(scratch)) is None


def test_a_redeemed_token_is_not_live(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml"}), emit=emit)
    assert run_token.redeem(root, "ask-20261013T000000-abcdef", emit.token, emit.script)
    assert warp_live.live_run_for_sizing(root, "state/sizings/a.yaml", tmpdir=str(tmp_path)) is None


def test_an_em_brief_beside_the_ask_reaches_the_emit_params(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    for name in ("c.md", "d.md"):
        (root / name).write_text("x\n", encoding="utf-8")
    args = {"ask": "a", "brief": "prefer X", "brief_file": "b.md", "context": "c.md"}
    mod.evaluate(_payload(root, args), emit=emit)
    params = emit.calls[0][0]
    assert (params["ask_brief"], params["ask_brief_file"], params["ask_context"]) == ("prefer X", "b.md", ["c.md"])
    mod.evaluate(_payload(root, {"sizing": "state/sizings/a.yaml", "context": ["c.md", "d.md"]}), emit=_Emit())


def test_prose_context_rides_the_brief_not_ask_context(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    note = "Sequence B after A.\nA lands first, then B."
    out = mod.evaluate(_payload(root, {"ask": "a", "context": note}), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    params = emit.calls[0][0]
    assert params["ask_brief"] == note
    assert "ask_context" not in params

    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a", "brief": "prefer X", "context": "do it in order"}), emit=emit)
    assert emit.calls[0][0]["ask_brief"] == "prefer X\n\ndo it in order"


def test_a_path_context_that_exists_reaches_ask_context_unchanged(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "docs").mkdir()
    (root / "docs" / "note.md").write_text("x\n", encoding="utf-8")
    absolute = tmp_path / "abs.md"
    absolute.write_text("x\n", encoding="utf-8")
    emit = _Emit()
    ctx = ["docs/note.md", str(absolute)]
    mod.evaluate(_payload(root, {"ask": "a", "context": ctx}), emit=emit)
    params = emit.calls[0][0]
    assert params["ask_context"] == ctx
    assert "ask_brief" not in params


@pytest.mark.parametrize("missing", ["docs/missing.md", "docs\\missing.md"])
def test_a_missing_path_shaped_context_is_refused_naming_it(tmp_path: Path, missing) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "a", "context": missing}), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny"
    assert missing in _hso(out)["permissionDecisionReason"]
    assert emit.calls == []


def test_a_mixed_context_list_splits_paths_from_prose(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "c.md").write_text("x\n", encoding="utf-8")
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a", "context": ["c.md", "run it v2.1 first"]}), emit=emit)
    params = emit.calls[0][0]
    assert params["ask_context"] == ["c.md"]
    assert params["ask_brief"] == "run it v2.1 first"


def test_a_submission_without_a_brief_adds_no_brief_params(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"ask": "a", "brief": "  ", "context": []}), emit=emit)
    assert not any(k.startswith("ask_") and k != "ask_source" for k in emit.calls[0][0])


def test_a_malformed_brief_is_refused_not_dropped(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    for bad in ({"brief": 3}, {"context": [1]}):
        out = mod.evaluate(_payload(root, {"ask": "a", **bad}), emit=emit)
        assert _hso(out)["permissionDecision"] == "deny"
    assert emit.calls == []


def test_a_brief_the_engine_refuses_is_named_in_the_deny(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit(raises=ValueError("--brief-file nope.md: no such file"))
    out = mod.evaluate(_payload(root, {"ask": "a", "brief_file": "nope.md"}), emit=emit)
    assert "nope.md: no such file" in _hso(out)["permissionDecisionReason"]


def test_the_deny_shape_names_the_brief_field() -> None:
    assert "brief:" in mod._ARGS_SHAPE and "brief_file" in mod._ARGS_SHAPE
    assert "asks:" in mod._ARGS_SHAPE


PARENT = "ask-parent-20261015T000000-aaaaaa"


class _Fanout:
    """Stands in for `dispatch.ask_fanout`: writes the slice sizings and the parent record."""

    def __init__(self, runs, raises=None) -> None:
        self.runs = runs  # [(run_id, label, after, status)]
        self.raises = raises
        self.calls: list = []

    def __call__(self, params: dict, root: Path) -> dict:
        self.calls.append((params, root))
        if self.raises:
            raise self.raises
        records = []
        for run_id, label, after, status in self.runs:
            rel = f"state/sizings/{run_id}.yaml"
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(
                f"em_analysis:\n  ask_parent: {PARENT} {run_id}\n", encoding="utf-8"
            )
            records.append(
                {"run_id": run_id, "label": label, "after": list(after), "slice_sizing": rel, "status": status}
            )
        parent = root / contract.parent_record_rel(PARENT)
        parent.parent.mkdir(parents=True, exist_ok=True)
        parent.write_text(
            json.dumps({"schema": "ask-parent", "version": 1, "parent_id": PARENT, "runs": records}),
            encoding="utf-8",
        )
        return {"parent_id": PARENT, "runs": [{"run_id": r[0], "label": r[1]} for r in self.runs]}


def _status(root: Path, run_id: str, status: str) -> None:
    path = root / contract.status_rel(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": run_id, "status": status}), encoding="utf-8")


def _asks(*names, **extra):
    return {"asks": [{"ask": f"ask {n}", "label": n} for n in names], **extra}


class _Launch:
    """Stands in for `fan_launcher.write_launcher`: records the children, returns a fixed script path."""

    def __init__(self, root: Path) -> None:
        self.calls: list = []
        self.script = root / "scratch" / "warp" / f"{PARENT}.launcher.workflow.mjs"

    def __call__(self, root, parent_id, children, session_id) -> Path:
        self.calls.append((root, parent_id, list(children), session_id))
        return self.script


def test_asks_launch_every_ready_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready"), ("r3", "c", ("r1",), "after")])
    emit, launch = _Emit(), _Launch(root)
    out = mod.evaluate(
        _payload(root, _asks("a", "b", "c", confirm_split=True), tool_use_id="toolu_1"),
        emit=emit, fanout=fan, launch=launch,
    )
    hso = _hso(out)
    assert hso["permissionDecision"] == "allow"
    assert fan.calls[0][0]["confirm_split"] is True and len(fan.calls[0][0]["asks"]) == 3
    assert emit.calls == []
    assert len(launch.calls) == 1
    _, parent_id, children, session_id = launch.calls[0]
    assert parent_id == PARENT and session_id == "sess-1"
    assert [c.run_id for c in children] == ["r1", "r2"]
    assert children[1].emit_params == {
        "session_id": "sess-1", "target_root": Path(root).as_posix(), "ask": True,
        "sizing_path": "state/sizings/r2.yaml", "reserved_run_id": "r2",
    }
    assert hso["updatedInput"] == {"scriptPath": str(launch.script)}
    reason = json.dumps(out)
    assert "Fire the listed" not in reason and "r3 (after)" in reason and "launcher's completion" in reason
    for run_id in ("r1", "r2"):
        rec = json.loads(warp_live._submission_path(root, run_id).read_text("utf-8"))
        assert rec["script_path"] == str(launch.script) and rec["tool_use_id"] == "toolu_1"
    assert not warp_live._submission_path(root, "r3").exists()


def test_one_ready_run_plus_a_held_run_emits_directly(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "held")])
    emit, launch = _Emit(), _Launch(root)
    out = mod.evaluate(_payload(root, _asks("a", "b")), emit=emit, fanout=fan, launch=launch)
    assert launch.calls == []
    assert emit.calls[0][0]["reserved_run_id"] == "r1"
    assert _hso(out)["updatedInput"]["scriptPath"] == emit.script
    assert "r2 (held)" in json.dumps(out) and "Fire the listed" not in json.dumps(out)


def test_a_launcher_the_engine_refuses_denies_with_its_reason(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])

    def boom(*_a):
        raise FileExistsError("launcher exists")

    out = mod.evaluate(_payload(root, _asks("a", "b")), emit=_Emit(), fanout=fan, launch=boom)
    assert _hso(out)["permissionDecision"] == "deny" and "launcher exists" in json.dumps(out)


def test_a_queued_run_is_not_listed_as_fireable(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "queued")])
    out = mod.evaluate(_payload(root, _asks("a", "b")), emit=_Emit(), fanout=fan)
    assert "state/sizings/r2.yaml" not in json.dumps(out)


def test_a_one_element_asks_array_is_an_ask(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([])
    emit = _Emit()
    mod.evaluate(_payload(root, _asks("a")), emit=emit, fanout=fan)
    assert fan.calls == []
    assert emit.calls[0][0] == {"session_id": "sess-1", "ask": "ask a", "ask_source": "pm"}


def _sources(fan):
    return [a.get("source") for a in fan.calls[0][0]["asks"]]


def test_call_level_relayed_source_reaches_the_fanout_on_every_item(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    out = mod.evaluate(_payload(root, _asks("a", "b", source="relayed")), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow"
    assert _sources(fan) == ["relayed", "relayed"]


def test_per_item_source_wins_over_the_call_level_default(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    args = {"asks": [{"ask": "a", "source": "relayed"}, {"ask": "b"}]}
    assert _hso(mod.evaluate(_payload(root, args), emit=_Emit(), fanout=fan))["permissionDecision"] == "allow"
    assert _sources(fan) == ["relayed", None]
    fan2 = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    args = {"asks": [{"ask": "a", "source": "pm"}, {"ask": "b"}], "source": "relayed"}
    mod.evaluate(_payload(_repo(tmp_path / "two"), args), emit=_Emit(), fanout=fan2)
    assert _sources(fan2) == ["pm", "relayed"]


def test_a_one_item_relayed_asks_array_collapses_to_a_relayed_ask(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"asks": [{"ask": "a", "source": "relayed"}]}), emit=emit, fanout=_Fanout([]))
    assert emit.calls[0][0]["ask_source"] == "relayed"
    mod.evaluate(_payload(root, {"asks": [{"ask": "a"}], "source": "relayed"}), emit=emit, fanout=_Fanout([]))
    assert emit.calls[1][0]["ask_source"] == "relayed"


def test_a_fanout_refusal_is_the_deny_text_verbatim(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([], raises=ValueError("Partition refused; unclaimed rows: R2."))
    emit = _Emit()
    out = mod.evaluate(_payload(root, _asks("a", "b")), emit=emit, fanout=fan)
    assert _hso(out)["permissionDecision"] == "deny"
    assert _hso(out)["permissionDecisionReason"] == "[coordinator] Partition refused; unclaimed rows: R2."
    assert emit.calls == []


def test_a_returned_fanout_refusal_is_named_not_reported_as_no_ready_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    def refusing(params, root):
        return {"exit_code": 1, "applied": False, "error": "no recorded PM turn"}

    emit = _Emit()
    out = mod.evaluate(_payload(root, _asks("a", "b")), emit=emit, fanout=refusing)
    reason = _hso(out)["permissionDecisionReason"]
    assert _hso(out)["permissionDecision"] == "deny"
    assert "no recorded PM turn" in reason and "no ready run" not in reason
    assert emit.calls == []


def test_the_reported_three_ask_relayed_shape_fires_one_and_orders_the_overlap(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    args = {
        "source": "relayed",
        "asks": [
            {"ask": "revise from peer", "label": "revise-from-peer",
             "writes": ["requirements_ledger.py", "ask_compose.py"]},
            {"ask": "revise pinned plan warn", "label": "revise-pinned-plan-warn",
             "writes": ["requirements_ledger.py"]},
            {"ask": "venv creation guard", "label": "venv-creation-guard", "writes": []},
        ],
    }
    fan = _Fanout([
        ("r1", "revise-from-peer", (), "ready"),
        ("r2", "revise-pinned-plan-warn", ("r1",), "after"),
        ("r3", "venv-creation-guard", (), "ready"),
    ])
    emit, launch = _Emit(), _Launch(root)
    out = mod.evaluate(_payload(root, args), emit=emit, fanout=fan, launch=launch)
    assert _hso(out)["permissionDecision"] == "allow"
    assert _sources(fan) == ["relayed"] * 3
    assert [a["writes"] for a in fan.calls[0][0]["asks"]][1] == ["requirements_ledger.py"]
    assert emit.calls == []
    assert [c.run_id for c in launch.calls[0][2]] == ["r1", "r3"]
    assert "r2 (after)" in json.dumps(out)


def test_the_reported_shape_partitions_into_two_firable_runs_and_one_ordered_after() -> None:
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    slices = [
        contract.AskSlice("revise-from-peer", "s1.yaml", (), ("requirements_ledger.py", "ask_compose.py"), None),
        contract.AskSlice("revise-pinned-plan-warn", "s2.yaml", (), ("requirements_ledger.py",), None),
        contract.AskSlice("venv-creation-guard", "s3.yaml", (), (), None),
    ]
    assert contract.after_edges(slices) == {0: (), 1: (0,), 2: ()}


def _fanned(tmp_path, runs) -> Path:
    root = _repo(tmp_path)
    mod.evaluate(_payload(root, _asks(*[r[1] for r in runs])), emit=_Emit(), fanout=_Fanout(runs))
    return root


def _submit_slice(root, run_id, **extra):
    emit = _Emit()
    out = mod.evaluate(
        _payload(root, {"sizing": f"state/sizings/{run_id}.yaml"}, tool_use_id=f"t-{run_id}", **extra),
        emit=emit,
    )
    return out, emit


def test_a_slice_with_a_landed_predecessor_binds_its_reserved_id(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "landed")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "allow"
    assert emit.calls[0][0]["reserved_run_id"] == "r2"


def test_a_slice_is_denied_naming_an_unlanded_predecessor(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "running")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "deny"
    assert "r1" in _hso(out)["permissionDecisionReason"] and "not landed" in _hso(out)["permissionDecisionReason"]
    assert emit.calls == []


def test_a_slice_behind_a_halted_predecessor_is_told_to_resubmit_fresh(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "halted")
    out, _ = _submit_slice(root, "r2")
    reason = _hso(out)["permissionDecisionReason"]
    assert 'fresh {ask, supersedes: "r2"}' in reason and "r1" in reason
    assert "dispatch.record_halted_run_landed" in reason


def test_a_halted_predecessor_whose_declared_writes_landed_releases_the_slice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "halted")
    from coordinator_core.ops.dispatch_emit import sibling_hold

    monkeypatch.setattr(sibling_hold, "_landed_work", lambda base, run_id, halted: "landed@abcdef012345")
    _halt_record(root, "r1", "docs/plans/p.md", "reviewed")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "allow"
    assert emit.calls[0][0]["reserved_run_id"] == "r2"


def _halt_record(root, run_id, plan_rel, plan_status) -> None:
    plan = root / plan_rel
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"---\nstatus: {plan_status}\n---\n# p\n", encoding="utf-8")
    record = root / "state" / "warp" / run_id / "halted.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"plan": plan_rel}), encoding="utf-8")


def test_a_halted_predecessor_whose_plan_is_implemented_releases_the_slice(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "halted")
    _halt_record(root, "r1", "docs/plans/p.md", "implemented")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "allow"
    assert emit.calls[0][0]["reserved_run_id"] == "r2"


def test_a_halted_predecessor_whose_plan_is_not_implemented_still_holds_the_slice(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "halted")
    _halt_record(root, "r1", "docs/plans/p.md", "reviewed")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "deny" and emit.calls == []


def test_a_superseded_slice_is_denied_naming_its_superseding_run(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "landed")
    marker = root / contract.superseded_rel("r2")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"superseded_by": "r9"}), encoding="utf-8")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "deny"
    assert "r2 is superseded by r9" in _hso(out)["permissionDecisionReason"] and emit.calls == []


def test_supersedes_on_a_held_slice_writes_the_marker_with_the_emitted_run_id(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "halted")
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "redo b", "supersedes": "r2"}), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    assert contract.read_superseded_by(root, "r2") == "ask-20261013T000000-abcdef"
    assert "Marked r2 superseded by ask-20261013T000000-abcdef." in _hso(out)["additionalContext"]


def test_supersedes_on_a_sizing_submission_marks_too(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/new.yaml", "supersedes": "r2"}), emit=_Emit())
    assert _hso(out)["permissionDecision"] == "allow"
    assert contract.read_superseded_by(root, "r2") == "ask-20261013T000000-abcdef"


@pytest.mark.parametrize("held_status", ["landed", "running"])
def test_supersedes_naming_a_landed_or_running_run_is_denied_before_emit(tmp_path: Path, held_status) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r2", held_status)
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "redo b", "supersedes": "r2"}), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny" and emit.calls == []
    assert contract.read_superseded_by(root, "r2") is None


def test_supersedes_over_an_existing_mark_is_denied_before_emit(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    marker = root / contract.superseded_rel("r2")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"superseded_by": "r9"}), encoding="utf-8")
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "redo b", "supersedes": "r2"}), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny" and emit.calls == []
    assert "r9" in _hso(out)["permissionDecisionReason"]


@pytest.mark.parametrize(
    "args",
    [
        {"asks": [{"ask": "a"}, {"ask": "b"}], "supersedes": "r2"},
        {"asks": [{"ask": "a"}], "supersedes": "r2"},
        {"ask": "x", "supersedes": 7},
        {"ask": "x", "supersedes": " "},
    ],
)
def test_supersedes_is_refused_on_asks_and_on_a_non_string(tmp_path: Path, args) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    out = mod.evaluate(_payload(root, args), emit=emit, fanout=_Fanout([]))
    assert _hso(out)["permissionDecision"] == "deny" and emit.calls == []
    assert "supersedes" in _hso(out)["permissionDecisionReason"]


def test_a_queued_slice_is_not_held_by_a_running_sibling(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", (), "queued")])
    _status(root, "r1", "running")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "allow" and emit.calls[0][0]["reserved_run_id"] == "r2"


def test_a_slice_is_still_denied_while_its_after_predecessor_runs(tmp_path: Path) -> None:
    root = _fanned(tmp_path, [("r1", "a", (), "ready"), ("r2", "b", ("r1",), "after")])
    _status(root, "r1", "running")
    out, emit = _submit_slice(root, "r2")
    assert _hso(out)["permissionDecision"] == "deny" and "r1" in _hso(out)["permissionDecisionReason"]
    assert emit.calls == []


def test_a_sizing_without_a_parent_marker_binds_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"sizing": "state/sizings/plain.yaml"}), emit=emit)
    assert "reserved_run_id" not in emit.calls[0][0]


def _op_root(tmp_path) -> tuple[Path, Path]:
    root = _repo(tmp_path)
    parent = root / contract.parent_record_rel(PARENT)
    parent.parent.mkdir(parents=True)
    parent.write_text('{"schema": "ask-parent", "version": 1, "parent_id": "p"}\n', encoding="utf-8")
    return root, parent


def test_reserved_id_bind_copies_the_parent_and_marks_running(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import op

    root, parent = _op_root(tmp_path)
    doc = {"em_analysis": {"ask_parent": f"{PARENT} r1"}}
    assert op._reserved_run(root, "r1", doc, "state/sizings/r1.yaml") == ("r1", PARENT)
    op._bind_reserved_run(root, "r1", PARENT)
    copy = root / contract.run_parent_copy_rel("r1")
    assert copy.read_text(encoding="utf-8") == parent.read_text(encoding="utf-8")
    assert json.loads((root / contract.status_rel("r1")).read_text(encoding="utf-8"))["status"] == "running"


def test_a_second_bind_of_one_reserved_id_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import op

    root, _ = _op_root(tmp_path)
    doc = {"em_analysis": {"ask_parent": f"{PARENT} r1"}}
    op._bind_reserved_run(root, "r1", PARENT)
    # A running status with no live run is settled halted and rebinds; only a live run refuses.
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda *_a, **_k: "r1")
    with pytest.raises(ValueError, match="already working"):
        op._reserved_run(root, "r1", doc, "state/sizings/r1.yaml")
    with pytest.raises(ValueError, match="already bound"):
        op._bind_reserved_run(root, "r1", PARENT)


def test_a_reserved_id_the_sizing_does_not_reserve_is_refused(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import op

    root, _ = _op_root(tmp_path)
    doc = {"em_analysis": {"ask_parent": f"{PARENT} r1"}}
    with pytest.raises(ValueError, match="not the run"):
        op._reserved_run(root, "r9", doc, "state/sizings/r1.yaml")
    with pytest.raises(ValueError, match="slice sizing_path"):
        op._reserved_run(root, "r1", None, None)



def test_a_one_item_relayed_ask_with_sender_keeps_the_fanout_arm_and_forwards_it(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready")])
    args = {"asks": [{"ask": "a", "source": "relayed", "sender": "coordinator-content-repo-dc", "relayed_text": "the words"}]}
    out = mod.evaluate(_payload(root, args), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow"
    item = fan.calls[0][0]["asks"][0]
    assert item["sender"] == "coordinator-content-repo-dc" and item["relayed_text"] == "the words"


def test_em_context_rides_the_brief_and_leaves_a_pm_ask_untouched(tmp_path: Path) -> None:
    emit = _Emit()
    args = {"ask": "the PM's words", "source": "pm", "em_context": "the EM's gloss", "brief": "prefer X"}
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    params = emit.calls[0][0]
    assert params["ask"] == "the PM's words" and params["ask_source"] == "pm"
    assert params["ask_brief"] == "prefer X\n\nEM context (not the PM's words):\nthe EM's gloss"
    assert "gloss" not in params["ask"]


def test_a_one_item_asks_collapse_carries_the_items_em_context(tmp_path: Path) -> None:
    emit = _Emit()
    args = {"asks": [{"ask": "pm words", "source": "pm", "em_context": "ctx"}]}
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit, fanout=_Fanout([]))
    assert _hso(out)["permissionDecision"] == "allow"
    params = emit.calls[0][0]
    assert params["ask"] == "pm words" and params["ask_source"] == "pm"
    assert params["ask_brief"].endswith("ctx")


def test_a_multi_item_asks_forwards_each_items_em_context_to_the_fanout(tmp_path: Path) -> None:
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    args = {"asks": [{"ask": "x", "source": "pm", "em_context": "ctx"}, {"ask": "y", "source": "pm"}]}
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=_Emit(), fanout=fan)
    assert _hso(out)["permissionDecision"] == "allow"
    sent = fan.calls[0][0]["asks"]
    assert sent[0]["em_context"] == "ctx" and sent[0]["ask"] == "x" and "em_context" not in sent[1]


@pytest.mark.parametrize(
    "args, needle",
    [
        ({"ask": "a", "em_context": 3}, "em_context must be a string."),
        ({"asks": [{"ask": "x"}, {"ask": "y", "em_context": ["c"]}]}, "asks[1].em_context must be a string."),
    ],
)
def test_a_non_string_em_context_is_refused(tmp_path: Path, args, needle) -> None:
    emit, fan = _Emit(), _Fanout([])
    out = mod.evaluate(_payload(_repo(tmp_path), args), emit=emit, fanout=fan)
    assert _hso(out)["permissionDecision"] == "deny"
    assert needle in _hso(out)["permissionDecisionReason"]
    assert emit.calls == [] and fan.calls == []


def test_the_module_docstring_names_em_context() -> None:
    assert "em_context" in mod.__doc__


def _archived(root: Path, dirname: str) -> None:
    """An archived `research.close` destination dir, as `docs/research/<date>-<topic>/`."""
    (root / "docs" / "research" / dirname).mkdir(parents=True)


def test_a_build_ask_with_archived_research_warns_naming_it_and_still_fires(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _archived(root, "2026-10-19-how-does-the-hook-warn")
    _archived(root, "2026-10-19-how-does-the-hook-warn-more")
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"ask": "How does the hook warn?", "source": "pm"}), emit=emit)

    hso = _hso(out)
    assert hso["permissionDecision"] == "allow" and len(emit.calls) == 1
    assert "Research artifacts for this ask already exist: docs/research/2026-10-19-how-does-the-hook-warn/." in (
        hso["additionalContext"]
    )
    assert "warn-more" not in hso["additionalContext"]


def test_a_build_sizing_with_archived_research_warns(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "state" / "sizings" / "2026-10-20-topic-x.yaml").write_text("name: x\n", encoding="utf-8")
    _archived(root, "2026-10-19-topic-x")
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/2026-10-20-topic-x.yaml"}), emit=_Emit())
    assert "docs/research/2026-10-19-topic-x/" in _hso(out)["additionalContext"]


def test_a_flat_research_file_for_the_ask_warns_naming_it(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    research = root / "docs" / "research"
    research.mkdir(parents=True)
    (research / "2026-10-19-how-does-the-hook-warn.md").write_text("x", encoding="utf-8")
    out = mod.evaluate(_payload(root, {"ask": "How does the hook warn?", "source": "pm"}), emit=_Emit())
    assert "docs/research/2026-10-19-how-does-the-hook-warn.md" in _hso(out)["additionalContext"]


def test_a_differently_worded_ask_for_the_same_subject_warns(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _archived(root, "2026-10-19-submission-hook-existing-research-warning")
    (root / "docs" / "research" / "2026-10-19-existing-research-warning-hook.md").write_text("x", encoding="utf-8")
    out = mod.evaluate(
        _payload(root, {"ask": "Warning for existing research on the submission hook", "source": "pm"}),
        emit=_Emit(),
    )
    ctx = _hso(out)["additionalContext"]
    assert "docs/research/2026-10-19-submission-hook-existing-research-warning/" in ctx
    assert "docs/research/2026-10-19-existing-research-warning-hook.md" in ctx


def test_an_unrelated_build_ask_gets_no_warning_beside_flat_research(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _archived(root, "2026-10-19-submission-hook-existing-research-warning")
    (root / "docs" / "research" / "2026-10-19-existing-research-warning-hook.md").write_text("x", encoding="utf-8")
    out = mod.evaluate(_payload(root, {"ask": "Rename the cache directory layout", "source": "pm"}), emit=_Emit())
    assert "Research artifacts" not in _hso(out)["additionalContext"]


def test_no_archived_research_means_no_warning(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _archived(root, "2026-10-19-something-else")
    out = mod.evaluate(_payload(root, {"ask": "Make X do Y.", "source": "pm"}), emit=_Emit())
    assert _hso(out)["permissionDecision"] == "allow"
    assert "Research artifacts" not in _hso(out)["additionalContext"]


def test_a_research_sizing_gets_no_existing_research_warning(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "state" / "sizings" / "topic-y.yaml").write_text("research:\n  question: q\n", encoding="utf-8")
    _archived(root, "2026-10-19-topic-y")
    out = mod.evaluate(_payload(root, {"sizing": "state/sizings/topic-y.yaml"}), emit=_Emit())
    assert _hso(out)["permissionDecision"] == "allow"
    assert "Research artifacts" not in _hso(out)["additionalContext"]


def _memo(root: Path, name: str, front: str) -> str:
    rel = f"state/cross-repo/inbox/{name}"
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(f"---\n{front}\n---\nbody\n", encoding="utf-8")
    return rel


def test_an_actioned_context_memo_advises_and_never_refuses(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    memo = _memo(root, "m1.md", "status: actioned\nactioned_commit: abcdef1234")
    out = mod.evaluate(_payload(root, {"ask": "Do X.", "context": [memo]}), emit=_Emit())
    hso = _hso(out)
    assert hso["permissionDecision"] == "allow"
    assert "m1.md is actioned (commit abcdef1234)" in hso["additionalContext"]


def test_an_open_context_memo_carries_no_advisory(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    memo = _memo(root, "m2.md", "status: open")
    out = mod.evaluate(_payload(root, {"ask": "Do X.", "context": [memo]}), emit=_Emit())
    hso = _hso(out)
    assert hso["permissionDecision"] == "allow"
    assert "may already be done" not in hso["additionalContext"]


def test_default_launch_defers_every_child_to_the_launcher_and_never_emits_in_the_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.fan_launcher import LaunchChild

    children = [
        LaunchChild(run_id=f"ask-r{i}", sizing_rel=f"state/sizings/ask-r{i}.yaml",
                    emit_params={"ask": True, "sizing_path": f"state/sizings/ask-r{i}.yaml"})
        for i in (1, 2, 3)
    ]
    seen: list = []
    monkeypatch.setattr(mod, "_default_emit", lambda params, repo_root: seen.append(params) or {})
    script = mod._default_launch(tmp_path, "ask-parent", children, None)
    assert seen == []
    text = script.read_text(encoding="utf-8")
    assert text.count("Not emitted in the hook") == 3
    assert len(list((tmp_path / "scratch" / "warp").glob("*.workflow.mjs"))) == 4  # three deferred emits plus the launcher


def test_default_launch_names_a_child_whose_deferred_script_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.fan_launcher import LaunchChild

    children = [
        LaunchChild(run_id=f"ask-r{i}", sizing_rel=f"state/sizings/ask-r{i}.yaml",
                    emit_params={"ask": True, "sizing_path": f"state/sizings/ask-r{i}.yaml"})
        for i in (1, 2)
    ]
    real = mod._write_deferred_script

    def write(root, params) -> Path:
        if params["sizing_path"].endswith("ask-r1.yaml"):
            raise OSError("disk full")
        return real(root, params)

    monkeypatch.setattr(mod, "_write_deferred_script", write)
    text = mod._default_launch(tmp_path, "ask-parent", children, None).read_text(encoding="utf-8")
    assert text.count("Not emitted in the hook") == 2
    assert len(list((tmp_path / "scratch" / "warp").glob("*.workflow.mjs"))) == 2  # one deferred emit plus the launcher


def test_default_launch_script_starts_every_ready_child_and_names_an_unstarted_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.fan_launcher import LaunchChild

    children = [
        LaunchChild(run_id=f"ask-r{i}", sizing_rel=f"state/sizings/ask-r{i}.yaml",
                    emit_params={"ask": True, "sizing_path": f"state/sizings/ask-r{i}.yaml"})
        for i in (1, 2, 3)
    ]
    text = mod._default_launch(tmp_path, "ask-parent", children, None).read_text(encoding="utf-8")
    for child in children:
        assert child.run_id in text  # every ready child is in the launcher's start set
    assert "status: 'not_started'" in text  # a child whose start never returned is named, not dropped
    assert "leg + ' leg '" in text  # and the reply names the leg it stopped at


def _deferred_params(root: Path, em_context: str, monkeypatch) -> dict:
    import threading

    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()
    try:
        env = mod.evaluate(
            _payload(root, {"ask": "build the thing", "source": "relayed", "em_context": em_context}),
            emit=lambda params, r: release.wait(30) and {},
        )
    finally:
        release.set()
        for worker in threading.enumerate()[1:]:
            worker.join(10)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    (script,) = (root / "scratch" / "warp").glob("defer-*.workflow.mjs")
    return json.loads(Path(json.loads(re.search(r"^const PARAMS_FILE = (.*);$", script.read_text(encoding="utf-8"), re.M).group(1))).read_text(encoding="utf-8"))


def test_submit_engine_ask_deferred_long_brief_rides_a_repo_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_brief

    root = _repo(tmp_path)
    params = _deferred_params(root, "context line. " * (mod.DEFERRED_BRIEF_INLINE_MAX // 8), monkeypatch)
    assert "ask_brief" not in params
    loaded = ask_brief.load_em_brief(root, brief=None, brief_file=params["ask_brief_file"])
    assert "context line." in loaded.text


def test_submit_engine_ask_deferred_short_brief_stays_inline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    params = _deferred_params(_repo(tmp_path), "short context", monkeypatch)
    assert "short context" in params["ask_brief"]
    assert "ask_brief_file" not in params


_REFIRE_CONTEXT = "partials on the wip branch; sibling 07ab10 owns the other files"


def _minted_overrun_refire(root: Path, monkeypatch):
    """A refire of a halted run with an em_context whose launcher emit overruns after minting."""
    rd = _halted_run(root, token_spent=False)

    def overran(emit, params, root_, budget_s=None, scan: bool = True):
        raise mod._EmitOverran("outran after minting", minted=True, run_ids=[_SPENT_RUN])

    monkeypatch.setattr(mod, "_emit_within_budget", overran)
    out = mod.evaluate(_payload(root, {"sizing": _SPENT_SIZING, "em_context": _REFIRE_CONTEXT}))
    return out, rd


def test_a_refire_hands_its_emit_to_the_launcher_and_persists_em_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The launcher child emits the resumed run (no emit in the hook); the em_context rides that
    deferred emit and is already in the run's notes before any script runs."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    root = _repo(tmp_path)
    out, rd = _minted_overrun_refire(root, monkeypatch)
    assert _hso(out)["permissionDecision"] == "allow", out
    launcher = Path(_hso(out)["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    assert '"error"' not in launcher and "defer-" in launcher
    (deferred,) = (root / "scratch" / "warp").glob("defer-*.workflow.mjs")
    carried = deferred.read_text(encoding="utf-8") + "".join(
        b.read_text(encoding="utf-8") for b in (root / "scratch" / "warp").glob("defer-*") if b.suffix in (".md", ".json")
    )
    assert _REFIRE_CONTEXT in carried
    assert any(_REFIRE_CONTEXT in n for n in rl.read_notes(rd))


def test_a_repeat_refire_does_not_duplicate_the_persisted_em_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    root = _repo(tmp_path)
    _, rd = _minted_overrun_refire(root, monkeypatch)
    (stored,) = rl.read_notes(rd)
    mod._persist_em_context(root, _SPENT_RUN, stored)
    assert rl.read_notes(rd) == [stored] and _REFIRE_CONTEXT in stored


def _count_mints(monkeypatch) -> list:
    minted: list = []
    monkeypatch.setattr(run_token, "escrowed", lambda root, run_id: None)
    monkeypatch.setattr(run_token, "mint", lambda *a, **k: minted.append(a) or "tok")
    monkeypatch.setattr(run_token, "escrow", lambda *a, **k: None)
    return minted


def _set_budget(monkeypatch, cell: list) -> None:
    """Install `cell` as the unspent-ms budget `_budget()` reads, undone with the monkeypatch."""
    import contextvars

    monkeypatch.setattr(mod, "_BUDGET_VAR", contextvars.ContextVar("submit_budget", default=cell))


def test_launcher_run_token_is_minted_while_hook_budget_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    minted = _count_mints(monkeypatch)
    _set_budget(monkeypatch, [5000.0])
    mod._ensure_launcher_run_token(_repo(tmp_path), "ask-r1", "state/sizings/x.yaml", "sess-1")
    assert len(minted) == 1


def test_launcher_run_token_mint_still_lands_once_hook_budget_is_spent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    minted = _count_mints(monkeypatch)
    _set_budget(monkeypatch, [0.0])
    mod._ensure_launcher_run_token(_repo(tmp_path), "ask-r1", "state/sizings/x.yaml", "sess-1")
    assert len(minted) == 1


def test_spent_budget_mint_joins_only_the_short_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    joins: list = []
    real = mod._write_leg

    def spy(label, fn, gated: bool = False, join_s=None):
        joins.append(join_s)
        return real(label, fn, gated=gated, join_s=join_s)

    monkeypatch.setattr(mod, "_write_leg", spy)
    _count_mints(monkeypatch)
    _set_budget(monkeypatch, [0.0])
    mod._ensure_launcher_run_token(_repo(tmp_path), "ask-r1", "state/sizings/x.yaml", "sess-1")
    assert joins == [mod._SPENT_WINDOW_MINT_JOIN_S]


def _refire_listings(monkeypatch, tmp_path) -> list:
    calls: list = []
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda *a: tmp_path / "managed")
    monkeypatch.setattr(warp_live, "run_for_ask", lambda *a, **k: calls.append(a) or None)
    return calls


def test_a_premintable_ask_no_premint_holds_lists_no_run_tokens_before_the_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    calls = _refire_listings(monkeypatch, tmp_path)
    env = mod.evaluate(_payload(root, {"ask": "build the thing", "source": "relayed"}))
    assert _hso(env)["permissionDecision"] == "allow"
    assert calls == []
    assert mod._ask_holder_pointer(root, "build the thing").read_text(encoding="utf-8").startswith("ask-")


def test_a_refire_of_a_premint_held_ask_still_runs_the_refire_join_and_a_stale_pointer_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    calls = _refire_listings(monkeypatch, tmp_path)
    mod.evaluate(_payload(root, {"ask": "build the thing", "source": "relayed"}))
    pointer = mod._ask_holder_pointer(root, "build the thing")
    first = pointer.read_text(encoding="utf-8")
    mod.evaluate(_payload(root, {"ask": "Build  the THING", "source": "relayed"}))
    assert len(calls) == 1
    assert pointer.read_text(encoding="utf-8") == first  # the join dropped the holderless pointer; the unlaunched premint is reused and re-pointed


def test_an_ask_with_a_brief_file_keeps_the_refire_join_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    (root / "brief.md").write_text("B", encoding="utf-8")
    calls = _refire_listings(monkeypatch, tmp_path)
    mod.evaluate(_payload(root, {"ask": "build the thing", "source": "relayed", "brief_file": "brief.md"}))
    assert len(calls) == 1

_STORED_SIZING = "state/sizings/2026-10-29-stored-prompts.yaml"
_STORED_RUN = "warp-2026-10-29-stored-prompts-20261029T010101-abc123"


def _halted_with_stored_script(root: Path, *, prompts_present: set[str]) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker

    stored_rel = f"scratch/warp/{_STORED_RUN}.workflow.mjs"
    rd = root / RECORD_DIR_ROOT / _STORED_RUN
    named = ("gate.md", "halt-commit.md")
    body = "".join(f"// Read {RECORD_DIR_ROOT}/{_STORED_RUN}/prompts/{n} in full\n" for n in named)
    for rel, text in ((_STORED_SIZING, "schema: sizing-object\n"), (stored_rel, body)):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (rd / "prompts").mkdir(parents=True, exist_ok=True)
    for name in prompts_present:
        (rd / "prompts" / name).write_text("p", encoding="utf-8")
    write_halt_marker(rd, halted="ledger-check", sizing_rel=_STORED_SIZING, run_base_sha="a" * 40)
    fp = hrr.fingerprint_for_run(root, rd, _STORED_SIZING, None)
    hrr.write(rd, hrr.build_record(
        composed_script_rel=stored_rel, hoisted_fragments=[], gate_verdict=None,
        landed_state_sha=None, fingerprint=fp, resume_plan_rel=None,
    ))


@pytest.mark.parametrize(("present", "launches_stored"), [({"gate.md", "halt-commit.md"}, True), ({"gate.md"}, False)])
def test_a_refire_launches_the_stored_script_only_when_every_prompt_it_names_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present, launches_stored) -> None:
    root = _repo(tmp_path)
    _halted_with_stored_script(root, prompts_present=present)
    spawned: list = []
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: spawned.append(run_id) or True)
    env = mod.evaluate(_payload(root, {"sizing": _STORED_SIZING}))
    launched = Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"])
    stored = root / f"scratch/warp/{_STORED_RUN}.workflow.mjs"
    assert (launched == stored) is launches_stored
    assert spawned == ([] if launches_stored else [_STORED_RUN])


@pytest.mark.parametrize("failure", ["oserror", "stalled"])
def test_a_refire_recomposes_when_the_prompt_check_fails_or_stalls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure) -> None:
    from coordinator_core.ops.dispatch_emit.halt_resume_record import STALLED

    root = _repo(tmp_path)
    _halted_with_stored_script(root, prompts_present={"gate.md", "halt-commit.md"})
    if failure == "oserror":
        def _boom(*_a):
            raise OSError("unreadable")
        monkeypatch.setattr(mod, "_script_names_missing_prompt", _boom)
    else:
        real = mod._bounded_call
        monkeypatch.setattr(mod, "_bounded_call", lambda key, fn, *a, **k: STALLED if key[0] == "script-prompts" else real(key, fn, *a, **k))
    spawned: list = []
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: spawned.append(run_id) or True)
    env = mod.evaluate(_payload(root, {"sizing": _STORED_SIZING}))
    launched = Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"])
    assert launched != root / f"scratch/warp/{_STORED_RUN}.workflow.mjs"
    assert spawned == [_STORED_RUN]


def test_a_refire_recomposes_a_stored_script_over_the_runner_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import emit

    root = _repo(tmp_path)
    _halted_with_stored_script(root, prompts_present={"gate.md", "halt-commit.md"})
    stored = root / f"scratch/warp/{_STORED_RUN}.workflow.mjs"
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", stored.stat().st_size - 1)
    spawned: list = []
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: spawned.append(run_id) or True)
    env = mod.evaluate(_payload(root, {"sizing": _STORED_SIZING}))
    assert Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"]) != stored
    assert spawned == [_STORED_RUN]


def _direct_start_root(tmp_path: Path, monkeypatch, body: str):
    from coordinator_core.ops.dispatch_emit import minted_run

    rel = "state/warp/r1/r1.run.js"
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text(body, encoding="utf-8")
    fire = {"repoRoot": "/r", "runToken": "tok"}
    monkeypatch.setattr(minted_run, "is_minted_only", lambda path: True)
    monkeypatch.setattr(minted_run, "start_args", lambda root, run_id, **_kw: {"ok": True, "script_path": rel, "fire_args": fire})
    return rel, fire


def test_direct_start_of_a_run_script_holding_its_reader_starts_that_script_with_fire_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rel, fire = _direct_start_root(tmp_path, monkeypatch, "const r = await workflow('x');\n")
    out = mod._direct_start(tmp_path, "r1", time.monotonic() + 5)
    assert out["hookSpecificOutput"]["updatedInput"] == {"scriptPath": str(tmp_path / rel), "args": fire}


def test_direct_start_of_a_launcher_child_script_goes_through_the_wrapper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rel, _ = _direct_start_root(tmp_path, monkeypatch, "export const body = 1;\n")
    out = mod._direct_start(tmp_path, "r1", time.monotonic() + 5)
    updated = out["hookSpecificOutput"]["updatedInput"]
    assert "args" not in updated and updated["scriptPath"] != str(tmp_path / rel)


def test_a_launcher_tail_tells_the_agent_an_unstarted_child_is_named_not_started(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mod, "_read_parent", lambda root, parent_id: None)
    launcher = mod._fan_tail(tmp_path, {"parent_id": "ask-parent-1"}, ["ask-1"], launcher=True)
    assert "`not_started`" in launcher and "refused at a child's start" in launcher
    assert "Started:" not in launcher and "Handed to the launcher: ask-1." in launcher
    assert "Started: ask-1." in mod._fan_tail(tmp_path, {"parent_id": "ask-parent-1"}, ["ask-1"], launcher=False)
    assert "not_started" not in mod._fan_tail(tmp_path, {"parent_id": "ask-parent-1"}, ["ask-1"], launcher=False)


def test_a_two_ready_asks_submission_writes_a_launcher_that_starts_both_and_names_not_started(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    fan = _Fanout([("r1", "a", (), "ready"), ("r2", "b", (), "ready")])
    out = mod.evaluate(_payload(root, _asks("a", "b")), emit=_Emit(), fanout=fan)
    hso = _hso(out)
    assert hso["permissionDecision"] == "allow"
    script = Path(hso["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    assert "r1" in script and "r2" in script and "status: 'not_started'" in script
    assert "`not_started`" in json.dumps(out) and "r1, r2" in json.dumps(out)


_C4_SIZING = "state/sizings/2026-11-24-completed-run-c4.yaml"
_C4_RUN = "warp-2026-11-24-completed-run-c4-20261124T200000-abc123"
_C4_OWNER = "c4-live-owner"


def _staged_run_whose_script_returned_a_halt(
    root: Path, monkeypatch: pytest.MonkeyPatch, land: bool = True
) -> tuple[Path, dict]:
    """A staged, token-holding run of a live owner whose script returned `halted_by` after a committed
    halt record: the no-marker exit of `land_returned_halt` (`land=False` leaves the run mid-stage, the
    control). Returns (run dir, the halt's next_action)."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_run_stage_at
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
    from coordinator_core.ops.dispatch_emit.returned_halt import land_returned_halt
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live", lambda sid: sid == _C4_OWNER)
    rd = root / RECORD_DIR_ROOT / _C4_RUN
    rd.mkdir(parents=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": _C4_SIZING}), encoding="utf-8")
    write_run_stage_at(rd, "staged", session_id=_C4_OWNER)
    stage = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))
    stage["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    (rd / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    run_token.mint(
        root, _C4_RUN, f"scratch/warp/{_C4_RUN}.workflow.mjs", session_id=_C4_OWNER, sizing_rel=_C4_SIZING
    )
    assert _run_is_live(root, _C4_RUN)
    next_action = halt_refire.refire_next_action(
        call=warp_fire.fire_command(_C4_SIZING), run_id=_C4_RUN, sizing=_C4_SIZING, halted="criterion"
    )
    if land:
        # A committed halt record is the script's own `halted.json`; `land_returned_halt` then writes nothing.
        write_halt_marker(
            rd, halted="criterion", sizing_rel=_C4_SIZING, reason="criterion unmet", next_action=next_action
        )
        assert (
            land_returned_halt(
                rd,
                {
                    "sizing": _C4_SIZING,
                    "halt_commit": {"committed": True},
                    "halted_by": {"halted": "criterion", "reason": "criterion unmet", "next_action": next_action},
                },
                launched_at=time.time() - 60,
            )
            is None
        )
    return rd, next_action


def _run_is_live(root: Path, run_id: str) -> bool:
    from coordinator_core.warm import live_runs

    return live_runs.run_is_live(root, run_id)


def _named_refire_args(next_action: dict) -> dict:
    match = re.search(r"args: (\{.*\})\}\)", next_action["call"])
    assert match, next_action["call"]
    return json.loads(match.group(1))


@pytest.mark.parametrize("extra", [{}, {"takeover": True}], ids=["named-refire", "takeover"])
def test_the_default_refire_of_a_halt_returned_through_the_no_marker_exit_is_not_refused_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict
) -> None:
    from coordinator_core.ops.dispatch_emit import run_terminality

    root = _repo(tmp_path)
    rd, next_action = _staged_run_whose_script_returned_a_halt(root, monkeypatch)
    args = _named_refire_args(next_action)
    assert args == {"sizing": _C4_SIZING}
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: True)

    out = mod.evaluate(
        _payload(root, {**args, **extra}, session_id=_C4_OWNER), emit=_Emit(), launch=lambda *a, **k: root / "launcher.mjs"
    )

    hso = _hso(out)
    assert f"Run {_C4_RUN} is live" not in hso.get("permissionDecisionReason", "")
    assert hso["permissionDecision"] == "allow"
    assert not _run_is_live(root, _C4_RUN)
    reply = run_terminality._handler({"run_dir": f"state/warp/{_C4_RUN}"}, repo_root=root)
    assert reply["ok"] and reply["terminal"] is True


def test_a_staged_run_with_a_live_owner_and_no_returned_halt_is_still_refused_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _staged_run_whose_script_returned_a_halt(root, monkeypatch, land=False)
    assert _run_is_live(root, _C4_RUN)

    out = mod.evaluate(_payload(root, {"sizing": _C4_SIZING}), emit=_Emit())

    assert _hso(out)["permissionDecision"] == "deny"
    assert f"Run {_C4_RUN} is live" in _hso(out)["permissionDecisionReason"]
