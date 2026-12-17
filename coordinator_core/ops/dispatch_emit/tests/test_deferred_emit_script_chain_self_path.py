"""A chain_handoff names a call that accepts the hand-off as written and resolves to the chained warp script."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.hooks.tests.test_submit_engine_ask_minted_stage_pending import (  # noqa: F401 -- fixtures
    _direct_script, _node, repo,
)
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.op import _unknown_param_refusal

_CHAIN_REL = "scratch/warp/warp-chain-2-20261101T202113-c742fc.workflow.mjs"
_EMIT_PARAMS = {
    "ask": True, "sizing_path": "state/sizings/chain.yaml", "session_id": "s-1", "target_root": "/r",
    "chain_parent": "ask-20261101T000000-aaaaaa", "launcher_child": True,
}
_FIRE_ARGS = {"repoRoot": "/r", "runToken": "tok"}


def _run(repo, tmp_path, handoff: dict) -> dict:
    return _node(_direct_script(repo), tmp_path, [], [{CHAIN_HANDOFF_KEY: handoff}])["out"]


@pytest.mark.spawns_process
def test_an_emitted_handoff_names_the_chained_script_to_fire_not_dispatch_emit(repo, tmp_path) -> None:
    handoff = {**_EMIT_PARAMS, "path": _CHAIN_REL, "run_id": "warp-chain-2", "fire_args": _FIRE_ARGS}
    out = _run(repo, tmp_path, handoff)
    assert out["status"] == "chain_handoff"
    assert out["chain_script_path"] == _CHAIN_REL and out["chain_script_path"].rsplit("/", 1)[-1].startswith("warp-")
    assert out["chain_fire_args"] == _FIRE_ARGS
    assert "Workflow({scriptPath: chain_script_path" in out["note"]
    assert "chain_emit_params" not in out
    # Re-running dispatch.emit on the dict as written is refused; the note no longer sends the EM there.
    assert _unknown_param_refusal(handoff) is not None


@pytest.mark.spawns_process
def test_an_unemitted_handoff_names_params_dispatch_emit_accepts(repo, tmp_path) -> None:
    handoff = {**_EMIT_PARAMS, "emit_error": "gate agent returned nothing", "sizing": "x"}
    out = _run(repo, tmp_path, handoff)
    assert out["status"] == "chain_handoff" and "chain_script_path" not in out
    assert out["chain_emit_params"] == _EMIT_PARAMS
    assert _unknown_param_refusal(out["chain_emit_params"]) is None
    assert "gate agent returned nothing" in out["note"] and "chain_emit_params" in out["note"]
    assert _unknown_param_refusal(handoff) is not None
