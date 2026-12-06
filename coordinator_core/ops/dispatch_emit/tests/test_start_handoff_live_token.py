"""A deferred start that hands a reader-holding run back hands over a live run token, and the one call it names starts the run."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, deferred_emit_script, minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX
from coordinator_core.ops.dispatch_emit.tests._receipt_check_fake import with_receipt
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put as _put_sizing, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_deferred_twin_reader_never_nests_incident import (
    _node, _put, _reader_holding_script,
)
from coordinator_core.ops.dispatch_emit.tests.test_refire_ledger_halted_sizing_resumes import _git

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

RUN = "warp-2026-10-01-gate-20261027T142436-989a2d"
RUN_REL = f"{RUN_DIR_ROOT}/{RUN}{RUN_SCRIPT_SUFFIX}"
SPENT = "spent or gone"


@pytest.fixture(autouse=True)
def _git_repo(repo):  # noqa: F811
    _git(repo, "init", "-q")


def _minted_reader_run(root):
    run_token.mint(root, RUN, RUN_REL, session_id="sess-handoff")
    (root / "state" / "warp" / RUN).mkdir(parents=True, exist_ok=True)
    _put(root, RUN_REL, _reader_holding_script(root))


def _start_relay(root) -> dict:
    reply = minted_run._handler({"run_id": RUN, "action": "start"}, root)
    assert reply["ok"] is True, reply
    return {k: reply[k] for k in ("ok", "fire_args") if reply.get(k) is not None}


def _handoff(root, tmp_path, start_relay: dict) -> dict:
    script = deferred_emit_script.write_deferred_script(root, {"ask": "build the thing", "preminted_run_id": RUN})
    stale = {"repoRoot": root.as_posix(), "runToken": "0" * 32}
    emit = with_receipt({"path": (root / RUN_REL).as_posix(), "run_id": RUN, "fire_args": stale})
    return _node(script, tmp_path, {"agentReplies": {"deferred-emit": emit, "handoff-start": start_relay}})


def _fire(root, fire_args: dict) -> dict:
    """The gate call the handed-over run makes first: top-level, with the token its fire args carry."""
    _put_sizing(root, tshirt="S", route="spec-dispatch")
    params = {"sizing_path": REL, "run_id": RUN}
    if fire_args.get("runToken"):
        params["require_live_token"] = True
    return ask_gate._handler(params, root)


def _refused_as_spent(reply: dict) -> bool:
    return SPENT in str((reply.get("halt") or {}).get("reason", ""))


def test_a_start_handoff_carries_a_token_the_run_record_holds_live(repo, tmp_path):  # noqa: F811
    _minted_reader_run(repo)
    got = _handoff(repo, tmp_path, _start_relay(repo))
    out = got["out"]
    assert out["status"] == "start_handoff" and out["run_id"] == RUN, got
    token = out["fire_args"].get("runToken")
    assert isinstance(token, str) and token != "0" * 32, out
    assert run_token.is_live(repo, RUN)
    assert not _refused_as_spent(_fire(repo, out["fire_args"]))


def test_a_run_whose_record_is_gone_is_still_refused_as_spent(repo):  # noqa: F811
    _minted_reader_run(repo)
    fire_args = _start_relay(repo)["fire_args"]
    run_token.discard(repo, RUN)
    assert not run_token.is_live(repo, RUN)
    assert _refused_as_spent(_fire(repo, fire_args))


def test_a_start_op_that_answers_no_fire_args_halts_the_handoff_by_name(repo, tmp_path):  # noqa: F811
    _minted_reader_run(repo)
    got = _handoff(repo, tmp_path, {"ok": False, "refusal": "emit_pending: the emit is still running"})
    out = got["out"]
    assert out["status"] == "failed" and out["run_id"] == RUN, got
    assert "emit_pending" in out["error"] and "halted_by" in out, got
