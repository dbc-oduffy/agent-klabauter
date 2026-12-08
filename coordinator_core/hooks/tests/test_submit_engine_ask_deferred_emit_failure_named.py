"""The hook's deferred minted start ends at once on a recorded `emit-failed:` refusal and quotes it to the starter."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_defer_slow_emit import _agent_calls, _node, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

pytestmark = pytest.mark.complete

RUN = "warp-x-9929be-20261208T131836-5161eb"
SIZING = "state/sizings/2026-12/x-9929be.yaml"


def _record(repo):
    assert emit_failure.record(repo, RUN, sizing_rel=SIZING, refusal="ValueError: plan state broke", session_id="s1")


def test_refusal_log_is_the_emit_failure_copy():
    assert mod.REFUSAL_LOG_REL is emit_failure.REFUSAL_LOG_REL
    assert mod.append_refusal_log is emit_failure.append_refusal_log


@pytest.mark.spawns_process
def test_start_script_ends_on_emit_failed_with_the_recorded_text(repo, tmp_path):
    _record(repo)
    refused = minted_run._handler({"run_id": RUN, "action": "start"}, repo)
    assert refused["ok"] is False and refused["refusal"].startswith("emit-failed:")
    got = _node(mod._write_minted_start_script(repo, [RUN]), tmp_path, [refused])
    assert _agent_calls(got) == 1 and got["waits"] == []
    assert got["out"]["status"] == "failed" and got["out"]["run_id"] == RUN
    assert refused["refusal"] in got["out"]["error"]
    assert "ValueError: plan state broke" in got["out"]["error"] and "script-missing" not in got["out"]["error"]


@pytest.mark.spawns_process
def test_a_script_missing_refusal_keeps_the_generic_did_not_start_text(repo, tmp_path):
    refusal = {"ok": False, "script_path": "", "refusal": "script-missing: no scratch/warp after 5s"}
    got = _node(mod._write_minted_start_script(repo, [RUN]), tmp_path, [refusal])
    assert got["out"]["status"] == "failed"
    assert got["out"]["error"].startswith(f"minted run {RUN} did not start (script-missing:")
