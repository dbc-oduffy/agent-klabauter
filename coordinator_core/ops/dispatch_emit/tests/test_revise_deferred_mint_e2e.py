"""A deferred-minted ask revised before its emit: workflow.revise queues Q1, and the deferred emit's
requirements.md and sizing register carry it; an unknown id refuses and the CLI exits 1."""

from __future__ import annotations

from pathlib import Path

import yaml

from coordinator_core import ipc
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.invoke.__main__ import _exit_code_for_response
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

repo = real.repo
EARLY = "EARLY-STEER keep the widget under 40 lines"
UNKNOWN = "ask-20991231T000000-000000"
_SIZING = {
    "schema": "sizing-object", "intent": "add the widget", "estimate": {"tshirt": "S", "provisional": True},
    "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
    "premise": {"provenance": "not-applicable", "evidence": "fixture"},
    "pm_verbatims": [{"turn": 1, "text": "add the widget"}],
}


def _revise(root: Path, params: dict) -> dict:
    handler = ipc.get_op_handler("workflow.revise")
    assert handler is not None
    return handler(params, repo_root=root)


def _mint_deferred(root: Path) -> tuple[str, dict]:
    """The state the hook leaves when it hands an emit off: the run is minted, its emit has not run."""
    params: dict = {}

    def held(emit_params: dict, _root: Path) -> dict:
        params.update(emit_params)
        raise RuntimeError("emit held for the test")

    mod.evaluate(real._payload(root, {"ask": "add the widget", "source": "relayed"}), emit=held)
    params.pop("_relay_expect", None)
    assert params, "the hook never reached its emit"
    run_id = run_token.new_ask_run_id()
    run_token.mint(root, run_id, f"scratch/warp/{run_id}.workflow.mjs", marker=True)
    params["preminted_run_id"] = run_id
    return run_id, params


def test_revise_before_a_deferred_emit_reaches_requirements_and_the_sizing_register(repo) -> None:
    run_id, params = _mint_deferred(repo)
    assert run_token.minted_at(repo, run_id) is not None
    assert not (repo / RUN_DIR_ROOT / run_id / rl.RUN_FILE).exists()
    reply = _revise(repo, {"run_id": run_id, "verbatim": EARLY})
    assert reply.get("error") is None, reply
    assert reply["ok"] is True and reply["held"] is True and reply["item"] == "Q1", reply
    assert _exit_code_for_response({"result": reply}, 99, "workflow.revise") == 0

    result = mod._default_emit(params, repo)
    assert result["run_id"] == run_id, result

    requirements = (repo / "state" / "warp" / run_id / "requirements.md").read_text(encoding="utf-8")
    assert EARLY in requirements
    assert EARLY in (repo / "scratch" / "warp" / f"{run_id}.workflow.mjs").read_text(encoding="utf-8")

    rel = "state/sizings/2026-12-04-e2e.yaml"
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(yaml.safe_dump(_SIZING, sort_keys=False), encoding="utf-8")
    rl.bind(repo, run_id, rel, ask_text="add the widget")
    register = rr.read_register((repo / rel).read_text(encoding="utf-8")).rows
    assert EARLY in [r["source_text"] for r in register], register


def test_unknown_run_id_refuses_and_the_cli_exit_is_nonzero(repo) -> None:
    _mint_deferred(repo)
    reply = _revise(repo, {"run_id": UNKNOWN, "verbatim": "x"})
    assert "unknown run" in reply["error"] and "held" not in reply
    assert not (repo / RUN_DIR_ROOT / UNKNOWN).exists()
    assert _exit_code_for_response({"result": reply}, 99, "workflow.revise") == 1


def test_any_op_result_with_a_top_level_error_exits_nonzero(repo) -> None:
    assert _exit_code_for_response({"result": {"error": "boom"}}, 99, "op.x") == 1
    assert _exit_code_for_response({"result": {"ok": True}}, 99, "op.x") == 0
