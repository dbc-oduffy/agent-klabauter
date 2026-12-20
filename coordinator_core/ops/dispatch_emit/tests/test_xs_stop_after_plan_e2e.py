"""End to end: an XS run submitted with `stop_after=plan` halts before any write with the sized-XS reason, and the
call its halt names (`stop_after: "none"`) continues the same run past the marker. Every leg drives the production
entry points: `engine_ask.submit`, `dispatch.emit`, the composed script under node (agent legs stubbed by label),
the halt record write and `dispatch.ask_stage`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate, ask_stage, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_PARKED,
    OP_ASK_STAGE,
    PARK_SOURCE_REPLY_KEY,
    PARKED_REPLY_KEY,
    SIZED_XS_FIELD,
    SIZED_XS_REASON,
    STOP_AFTER_FILE,
    STOP_AFTER_PLAN,
    parked_next_action,
    record_dir,
    stop_after_source,
    write_stop_after_clear,
    write_stop_after_marker,
)
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_parked_after_plan as parked
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as handle
from coordinator_core.ops.dispatch_emit.tests import test_size_then_plan_e2e as e2e
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN as STAGEABLE_PLAN, PLAN_REL as STAGEABLE_REL
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "11111111-2222-3333-4444-555555555555"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_CALL_PREFIX = "args: "
_M_REL = "state/sizings/2026-12-19-m-slice.yaml"
_M_REL_2 = "state/sizings/2026-12-19-m-slice-two.yaml"
_M_DOC = {
    "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
    "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
    "premise": {"provenance": "not-applicable", "evidence": "fixture"},
    "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    "interaction_mode": "pm", "deliverable_id": "dlv-m-slice-abc123",
    "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-19", "mode": "pm"}},
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fixture repo as an EM caller sees it: gates open, the fire recorded and never run, emit run in-process."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {"COORDINATOR_AGENT_VENDOR": "claude"}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    monkeypatch.setattr(hook, "_EMIT_ANSWER_PATH_S", 120.0)
    monkeypatch.setattr(hook, "_is_first_turn", lambda _payload: True)
    monkeypatch.setattr(fire_op, "_workflow_fire", lambda params, cwd: {"fire_id": "f1", "run_id": params.get("run_id")})
    (tmp_path / STAGEABLE_REL).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / STAGEABLE_REL).write_text(STAGEABLE_PLAN, encoding="utf-8", newline="\n")
    (tmp_path / "src").mkdir()
    (tmp_path / _M_REL).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / _M_REL).write_text(yaml.safe_dump(_M_DOC, sort_keys=False), encoding="utf-8", newline="\n")
    return tmp_path


def _submit(repo: Path, **args) -> dict:
    """`engine_ask.submit` at default arguments, as the EM session calls it."""
    return op._engine_ask_submit(
        {"session_id": SESSION, "caller": "claude-em", "cwd": str(repo), "executor": "headless", **args}, repo
    )


def _run_node(script: str, replies: dict, args: dict, token: str) -> dict:
    cfg = {"token": token, "verify": {"items": handle._MET["items"]}, "commit": handle._LANDED, "replies": replies, "args": args}
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "-"], input=handle._NODE_PROGRAM,
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _xs_sizing(repo: Path, monkeypatch, capsys, run_id: str):
    """The sizing the scout leg of `run_id` writes: a real assemble, then the real gate verdict. XS needs `writes`."""
    scout = e2e._scout("XS", [])
    today = date.today()
    rel = f"state/sizings/{today:%Y-%m}/{today.isoformat()}-{scout['name']}-{run_id.rsplit('-', 1)[1]}.yaml"
    decision = e2e._assemble(repo, e2e._sizing_args(scout, rel, []), monkeypatch, "ceo", capsys)
    verdict = ask_gate.gate(repo, rel, writes=scout["writes"]).to_json()
    assert verdict["arm"] == "xs", verdict
    return scout, decision, verdict, rel


def _submit_halts_sized_xs(repo: Path, monkeypatch, capsys):
    """Submit a raw ask with stop_after=plan, run its script under node with the scout sizing it XS, land the halt."""
    reply = _submit(repo, ask="add a thing", ask_source="relayed", stop_after=STOP_AFTER_PLAN)
    run_id = reply["run_id"]
    scout, decision, verdict, rel = _xs_sizing(repo, monkeypatch, capsys, run_id)
    replies = {**e2e._stub(scout, decision, verdict), "gate": verdict}
    out = _run_node(Path(reply["script_path"]).read_text(encoding="utf-8"), replies, reply["fire_params"]["args"], reply["fire_args"]["runToken"])
    halt = out["result"]["halted_by"]
    rd = record_dir(repo, run_id)
    halted_run.write_halt_marker(rd, halted=halt["halted"], sizing_rel=halt["sizing"], reason=halt["reason"], next_action=halt["next_action"])
    return run_id, rel, scout, out, rd


def _call_args(marker: dict) -> dict:
    call = marker["next_action"]["call"]
    return json.loads(call[call.index(_CALL_PREFIX) + len(_CALL_PREFIX):-len("})")])


def _resubmit(repo: Path, monkeypatch, args: dict) -> tuple[dict, dict]:
    """Submit `args` through `engine_ask.submit`; the launcher's one child emit is then run as the launcher runs it."""
    children: list = []
    real = hook._default_launch

    def launch(root, parent_id, kids, session_id):
        children.extend(kids)
        return real(root, parent_id, kids, session_id)

    monkeypatch.setattr(hook, "_default_launch", launch)
    reply = _submit(repo, **args)
    assert "refused" not in reply, reply
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    params = {k: v for k, v in children[-1].emit_params.items() if k != "reserved_run_id"}
    emitted = _dispatch_emit({**params, "launcher_child": True})
    assert "error" not in emitted, emitted
    return reply, emitted


def _stage(repo: Path, run_id: str, writes=()) -> dict:
    return ask_stage._handler({"run_id": run_id, "plan_path": STAGEABLE_REL, "writes": list(writes)}, repo_root=repo)


def _no_executor(out: dict) -> bool:
    return not [lab for lab in (c["label"] for c in out["calls"]) if lab and lab.startswith(("work:", "C", "executor", "verify"))]


def test_a_sized_xs_run_under_stop_after_plan_halts_before_any_write_with_the_clear_call(repo, monkeypatch, capsys) -> None:
    run_id, rel, scout, out, rd = _submit_halts_sized_xs(repo, monkeypatch, capsys)
    result = out["result"]
    assert "route" not in result, result
    assert [c["label"] for c in out["calls"]] == ["size", "halt-commit"]
    assert _no_executor(out)
    halt = result["halted_by"]
    assert halt["halted"] == HALT_PARKED and halt[SIZED_XS_FIELD] is True and halt["reason"] == SIZED_XS_REASON
    assert halt["plan"] is None and "Plan landed" not in json.dumps(halt)
    assert not list((repo / "state" / "warp").glob("*/manifest.json"))
    marker = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["halted"] == HALT_PARKED and marker[SIZED_XS_FIELD] is True and marker["reason"] == SIZED_XS_REASON
    assert marker["next_action"]["stop_after"] == "none"
    assert _call_args(marker) == {"sizing": rel, "resume_run_id": run_id, "writes": scout["writes"], "stop_after": "none"}


def test_the_halts_own_call_submitted_unedited_continues_the_same_run_past_the_marker(repo, monkeypatch, capsys) -> None:
    run_id, rel, scout, _out, rd = _submit_halts_sized_xs(repo, monkeypatch, capsys)
    args = _call_args(json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8")))
    assert stop_after_source(repo, run_id) is not None

    reply, emitted = _resubmit(repo, monkeypatch, args)
    assert reply["run_id"] == run_id
    successor = emitted["run_id"]
    assert json.loads((record_dir(repo, successor) / "run.json").read_text(encoding="utf-8"))["resumed_from"] == run_id
    assert not (record_dir(repo, successor) / STOP_AFTER_FILE).exists()
    # catches a missing clear (C2): the successor's lineage would still carry the ask run's live marker
    assert stop_after_source(repo, successor) is None
    script = Path(emitted["path"]).read_text(encoding="utf-8")
    assert OP_ASK_STAGE in script
    staged = _stage(repo, successor, scout["writes"])
    assert PARKED_REPLY_KEY not in staged, staged


def test_a_refire_without_the_clear_halts_sized_xs_again_with_the_same_clear_call(repo, monkeypatch, capsys) -> None:
    run_id, rel, scout, first, rd = _submit_halts_sized_xs(repo, monkeypatch, capsys)
    args = _call_args(json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8")))
    plain = {k: v for k, v in args.items() if k != "stop_after"}

    _reply, emitted = _resubmit(repo, monkeypatch, plain)
    script = Path(emitted["path"]).read_text(encoding="utf-8")
    gate = {"arm": "xs", "halt": None, "baton": None, "resume_ledger": None, "tshirt": "XS", "route": "dispatch", "run_id": emitted["run_id"]}
    out = _run_node(script, {"gate": gate, "gate-stage": gate}, {"runToken": handle._TOKEN}, handle._TOKEN)
    halt = out["result"]["halted_by"]
    assert halt["halted"] == HALT_PARKED and halt[SIZED_XS_FIELD] is True and halt["reason"] == SIZED_XS_REASON
    assert halt["next_action"]["stop_after"] == "none" and _no_executor(out)
    assert '"stop_after": "none"' in halt["next_action"]["call"] and f'"sizing": "{rel}"' in halt["next_action"]["call"]


def test_a_run_that_learns_xs_at_stage_from_a_revise_marker_halts_sized_xs_under_node(repo, monkeypatch, capsys) -> None:
    run_id = _submit(repo, ask="add a thing", ask_source="relayed")["run_id"]
    scout, decision, verdict, rel = _xs_sizing(repo, monkeypatch, capsys, run_id)
    sized = _dispatch_emit({"ask": True, "sizing_path": rel, "writes": scout["writes"], "target_root": str(repo)})
    assert "error" not in sized, sized
    write_stop_after_marker(record_dir(repo, sized["run_id"]), STOP_AFTER_PLAN, "workflow.revise")

    staged = ask_stage._handler({"run_id": sized["run_id"], "writes": scout["writes"]}, repo_root=repo)
    assert staged[PARKED_REPLY_KEY] == STOP_AFTER_PLAN and staged[PARK_SOURCE_REPLY_KEY]["sized_xs"] is True, staged

    out = handle._run(handle._script(monkeypatch), staged)
    halt = out["result"]["halted_by"]
    assert halt["halted"] == HALT_PARKED and halt[SIZED_XS_FIELD] is True and halt["reason"] == SIZED_XS_REASON
    assert halt["next_action"]["stop_after"] == "none" and '"resume_run_id": "run-1"' in halt["next_action"]["call"]
    assert "Plan landed" not in json.dumps(halt) and "after plan" not in json.dumps(halt)
    assert handle._no_executor(out)


def test_an_m_sizing_under_stop_after_plan_still_parks_with_plan_landed_and_its_plain_refire_stages(repo, tmp_path, monkeypatch, capsys, m_plus_known_arm) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-parked-after-plan")
    scout, decision, verdict, rel = e2e._fixture(tmp_path, monkeypatch, capsys, "M", "ceo", [])
    stub = {**e2e._stub(scout, decision, verdict), "gate": verdict}
    parked._slot_gate(monkeypatch)
    out = e2e._run_script(parked._fill_gate(parked._emit_time_script(sizing_rel=rel), verdict), stub)
    halt = out["result"]["halted_by"]
    assert halt["halted"] == HALT_PARKED and SIZED_XS_FIELD not in halt
    assert halt["next_action"].startswith(parked_next_action(e2e.PLAN_PATH))
    assert f"Plan landed: {e2e.PLAN_PATH}" in halt["next_action"]

    monkeypatch.chdir(repo)
    ask_id = _dispatch_emit({"ask": "add a thing", "stop_after": STOP_AFTER_PLAN, "target_root": str(repo)})["run_id"]
    parked_reply = _stage(repo, ask_id)
    assert parked_reply[PARKED_REPLY_KEY] == STOP_AFTER_PLAN
    halted_run.write_halt_marker(record_dir(repo, ask_id), halted=HALT_PARKED, sizing_rel=_M_REL, plan_rel=STAGEABLE_REL)
    assert PARKED_REPLY_KEY not in _stage(repo, ask_id)


def test_stop_after_plan_on_a_recorded_xs_sizing_is_refused_by_submit_and_by_the_workflow_hook(repo, monkeypatch, capsys) -> None:
    scout, _decision, _verdict, rel = _xs_sizing(repo, monkeypatch, capsys, "ask-20261219T000000-abcdef")

    reply = _submit(repo, sizing=rel, writes=scout["writes"], stop_after=STOP_AFTER_PLAN, fire=False)
    assert reply["refused"] == "gate-refused" and "recorded XS" in reply["reason"], reply

    emitted: list = []
    payload = {
        "tool_name": "Workflow", "session_id": "sess-1", "cwd": str(repo), "transcript_path": str(repo / "t.jsonl"),
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": rel, "writes": scout["writes"], "stop_after": STOP_AFTER_PLAN}},
    }
    envelope = hook.evaluate(payload, emit=lambda params, root: emitted.append(params) or {})
    assert envelope["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "recorded XS" in envelope["hookSpecificOutput"]["permissionDecisionReason"]
    assert emitted == []
    assert not (repo / "state" / "warp").is_dir() or not list((repo / "state" / "warp").iterdir())


def test_an_m_run_under_a_live_chain_parent_marker_parks_and_one_under_a_cleared_chain_parent_does_not(repo, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    parent = _dispatch_emit({"ask": "add a thing", "stop_after": STOP_AFTER_PLAN, "target_root": str(repo)})["run_id"]
    live = _dispatch_emit({"ask": True, "sizing_path": _M_REL, "target_root": str(repo), "chain_parent": parent})
    assert "error" not in live, live
    assert (record_dir(repo, live["run_id"]) / STOP_AFTER_FILE).is_file()
    assert _stage(repo, live["run_id"])[PARKED_REPLY_KEY] == STOP_AFTER_PLAN

    write_stop_after_clear(repo, record_dir(repo, parent))
    (repo / _M_REL_2).write_text(yaml.safe_dump({**_M_DOC, "deliverable_id": "dlv-m-slice-def456"}, sort_keys=False), encoding="utf-8", newline="\n")
    cleared = _dispatch_emit({"ask": True, "sizing_path": _M_REL_2, "target_root": str(repo), "chain_parent": parent})
    assert "error" not in cleared, cleared
    assert not (record_dir(repo, cleared["run_id"]) / STOP_AFTER_FILE).exists()
    assert stop_after_source(repo, cleared["run_id"]) is None
    assert PARKED_REPLY_KEY not in _stage(repo, cleared["run_id"])
