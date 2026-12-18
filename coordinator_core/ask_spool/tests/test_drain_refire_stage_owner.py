"""A drain-minted refire's run stage names the run's owner (`_as_run_owner`), never the session the drain runs in."""

from __future__ import annotations

import contextvars
import json
import threading

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RESUME_RUN_ID_ARG, RUN_STAGE_FILE, SUBMITTER_FIELD, read_run_stage, record_dir, write_run_stage_at,
)
from coordinator_core.session import core as session_core

OWNER = "01a27ccf-52b2-7af0-a937-775a29e809b8"
DRAINING = "01a26ac0-2fa0-7983-8683-1dee27517330"
SPOOLER = "0f6c2b1e-1111-4222-8333-444455556666"
RUN = "ask-20261218T014027-6070d0"
CHILD = "ask-20261218T014330-28b2b8"


@pytest.fixture(autouse=True)
def _draining_session(monkeypatch):
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(var, DRAINING)
    monkeypatch.setattr(drain, "_session_positively_dead", lambda root, sid: False)


def _halted_run_owned_by(root, owner):
    path = record_dir(root, RUN) / RUN_STAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage": "halted", "session_id": owner}), encoding="utf-8")


def _payload(session):
    return {"session_id": session, "tool_input": {"name": "coordinator:engine-ask", "args": {RESUME_RUN_ID_ARG: RUN}}}


def _hook(root, *, worker_thread):
    """A submit hook that mints CHILD and stamps its run stage with no explicit session, as the resume route does."""

    def stamp():
        write_run_stage_at(record_dir(root, CHILD), "minted")

    def evaluate(payload):
        if worker_thread:
            ctx = contextvars.copy_context()
            thread = threading.Thread(target=lambda: ctx.run(stamp))
            thread.start()
            thread.join()
        else:
            stamp()
        script = root / "scratch" / "warp" / f"{CHILD}.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("// script", encoding="utf-8")
        return {"hookSpecificOutput": {
            "permissionDecision": "allow", "updatedInput": {"scriptPath": str(script), "args": {}},
            "permissionDecisionReason": f"Submitted to the engine as run {CHILD}.",
        }}

    return evaluate


@pytest.mark.parametrize("worker_thread", [False, True])
@pytest.mark.parametrize("spooler", ["pending-oracle", "stranded-wait"])
def test_an_engine_written_refire_minted_under_another_session_stamps_the_owner(tmp_path, spooler, worker_thread):
    _halted_run_owned_by(tmp_path, OWNER)
    assert session_core.resolve_session_id() == DRAINING
    run_id = drain._mint(tmp_path, {"session_id": spooler}, _payload(spooler), _hook(tmp_path, worker_thread=worker_thread), set())
    assert run_id == CHILD
    stage = read_run_stage(tmp_path, CHILD)
    assert stage["session_id"] == OWNER and stage[SUBMITTER_FIELD] == OWNER


def test_a_real_submitter_keeps_its_own_stamp_and_the_drain_session_is_never_stamped(tmp_path):
    _halted_run_owned_by(tmp_path, OWNER)
    drain._mint(tmp_path, {"session_id": SPOOLER}, _payload(SPOOLER), _hook(tmp_path, worker_thread=False), set())
    stage = read_run_stage(tmp_path, CHILD)
    assert stage["session_id"] == SPOOLER and stage[SUBMITTER_FIELD] == SPOOLER


def test_the_identity_binding_does_not_outlive_the_mint(tmp_path):
    _halted_run_owned_by(tmp_path, OWNER)
    drain._mint(tmp_path, {"session_id": "pending-oracle"}, _payload("pending-oracle"), _hook(tmp_path, worker_thread=False), set())
    assert session_core.carried_session_id() == ""
    assert session_core.resolve_session_id() == DRAINING
