"""A minted-run start script follows its run's chain hand-off and staged twin itself, so one fire reaches execution."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_minted_stage_pending import (
    RUN_ID, RUN_REL, _node, _pending, _starts, _twin, repo,  # noqa: F401
)
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY, STAGE_PENDING_KEY

_CHAIN_REL = "scratch/warp/warp-chain-2-20261101T202113-c742fc.workflow.mjs"
_START_REPLY = {"ok": True, "script_path": RUN_REL}


def _handoff(path: str = _CHAIN_REL) -> dict:
    return {CHAIN_HANDOFF_KEY: {"path": path, "run_id": "warp-chain-2", "launcher_child": True}}


def test_minted_start_script_splices_the_chain_follow_block(repo) -> None:
    text = mod._write_minted_start_script(repo, [RUN_ID]).read_text(encoding="utf-8")
    assert "_followChain" in text and f"r.{CHAIN_HANDOFF_KEY}" in text and "__" not in text.replace("__proto__", "")


@pytest.mark.spawns_process
def test_a_raw_ask_chain_hand_off_runs_from_one_fire(repo, tmp_path) -> None:
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [_START_REPLY], [_handoff(), {"done": True}])
    assert [s["scriptPath"] for s in _starts(got)] == [f"{repo.as_posix()}/{RUN_REL}", f"{repo.as_posix()}/{_CHAIN_REL}"]
    assert got["out"] == {"done": True, "chained_from": RUN_ID}
    assert CHAIN_HANDOFF_KEY not in got["out"]


@pytest.mark.spawns_process
def test_the_chained_run_stage_pending_starts_its_staged_twin(repo, tmp_path) -> None:
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [_START_REPLY], [_handoff(), _pending(), {"done": True}])
    starts = _starts(got)
    assert len(starts) == 3 and ".staged-" in starts[2]["scriptPath"]
    assert STAGE_PENDING_KEY not in got["out"]


@pytest.mark.spawns_process
def test_a_plain_result_is_returned_with_one_start(repo, tmp_path) -> None:
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [_START_REPLY], [{"done": True}])
    assert len(_starts(got)) == 1 and got["out"] == {"done": True}


@pytest.mark.spawns_process
def test_a_chain_path_naming_the_ask_itself_still_starts_nothing_more(repo, tmp_path) -> None:
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [_START_REPLY, {"path": "", "run_id": "", "fire_args": {}, "error": "x"}], [_handoff(RUN_REL)])
    assert len(_starts(got)) == 1
    assert got["out"]["status"] == "failed"
