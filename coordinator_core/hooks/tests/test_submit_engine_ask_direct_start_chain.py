"""A direct-start script follows the chain hand-off its ask run returns, exactly as the deferred start does."""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_minted_stage_pending import (
    FIRE_ARGS, RUN_ID, RUN_REL, _direct_script, _node, _pending, _starts, repo,  # noqa: F401
)
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

_CHAIN_REL = "scratch/warp/warp-chain-2-20261101T202113-c742fc.workflow.mjs"
_CHAIN_REL_3 = "scratch/warp/warp-chain-3-20261101T202114-c742fd.workflow.mjs"


def _handoff(path: str = _CHAIN_REL) -> dict:
    return {CHAIN_HANDOFF_KEY: {"path": path, "run_id": "warp-chain-2", "launcher_child": True}}


















@pytest.mark.spawns_process
def test_a_plain_result_is_returned_without_a_hop(repo, tmp_path: Path) -> None:
    got = _node(_direct_script(repo), tmp_path, [], [{"done": True}])
    assert got["out"] == {"done": True} and len(_starts(got)) == 1


