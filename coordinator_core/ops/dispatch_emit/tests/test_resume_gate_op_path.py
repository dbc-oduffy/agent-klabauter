"""A resume through `op._dispatch_emit` (no submit hook) passes the resume gate: a cancelled run and a foreign
driver are refused, a takeover resumes and is logged, the same driver resumes."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.hooks.tests.test_submit_engine_ask_resume_gate import (  # noqa: F401
    BOOT,
    iso_liveness,
    write_dead_session,
    write_live_session,
    write_transcript,
)
from coordinator_core.ops.dispatch_emit import op, resume_gate
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.resume_gate import TAKEOVER_LOG
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    REL,
    WARP,
    _halt,
    composed,
    repo,
)

pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("iso_liveness")]


def _drive(repo, session, **extra):
    return op._dispatch_emit({"ask": True, "sizing_path": REL, "session_id": session, **extra}, repo_root=repo)


def _stage(repo, session):
    (record_dir(repo, WARP) / "run-stage.json").write_text(
        json.dumps({"stage": "commit", "session_id": session}), encoding="utf-8")


def test_a_cancelled_run_is_refused_on_the_op_path(repo, composed):
    _halt(repo, WARP, "a" * 40)
    path = record_dir(repo, WARP) / "halted.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "halted": "cancelled"}), encoding="utf-8")
    with pytest.raises(ValueError, match="cancelled.*fresh"):
        _drive(repo, "s1")


def test_a_foreign_driver_is_refused_on_the_op_path(repo, composed):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "other")
    with pytest.raises(ValueError, match="takeover"):
        _drive(repo, "s1")
    assert not (record_dir(repo, WARP) / TAKEOVER_LOG).exists()


def test_a_foreign_driver_with_takeover_resumes_and_logs_on_the_op_path(repo, composed):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "other")
    reply = _drive(repo, "s1", takeover={"reason": "peer died"})
    assert "run_id" in reply, reply
    assert reply["run_id"] == WARP
    (row,) = [json.loads(l) for l in (record_dir(repo, WARP) / TAKEOVER_LOG).read_text().splitlines()]
    assert (row["from_session"], row["to_session"], row["reason"]) == ("other", "s1", "peer died")


def test_the_same_driver_resumes_on_the_op_path(repo, composed):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "s1")
    assert _drive(repo, "s1")["run_id"] == WARP
    assert not (record_dir(repo, WARP) / TAKEOVER_LOG).exists()


def _rows(repo) -> list:
    path = record_dir(repo, WARP) / TAKEOVER_LOG
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_a_dead_driver_is_taken_over_by_a_default_refire_on_the_op_path(repo, composed):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "other")
    pid = write_dead_session(repo, "other")
    assert _drive(repo, "s1")["run_id"] == WARP
    (row,) = _rows(repo)
    assert (row["from_session"], row["to_session"], row["automatic"]) == ("other", "s1", True)
    assert row["liveness_basis"] == "stable-pid" and row["evidence"]["stable_pid"] == str(pid)


def test_a_live_driver_is_refused_by_a_default_refire_on_the_op_path(repo, composed):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "other")
    write_live_session(repo, "other")
    with pytest.raises(ValueError, match="other.*is live.*takeover"):
        _drive(repo, "s1")
    assert _rows(repo) == []


def test_a_driver_with_no_local_record_is_refused_as_unproven_on_the_op_path(repo, composed, monkeypatch):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "other")
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: time.time())
    with pytest.raises(ValueError, match="could not be proven dead.*takeover"):
        _drive(repo, "s1")
    assert _rows(repo) == []


def test_a_driver_whose_only_trace_predates_the_boot_is_taken_over_on_the_op_path(
    repo, composed, monkeypatch, iso_liveness
):
    _halt(repo, WARP, "a" * 40)
    _stage(repo, "other")
    write_transcript(iso_liveness, "other", BOOT - 3600)
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: BOOT)
    assert _drive(repo, "s1")["run_id"] == WARP
    (row,) = _rows(repo)
    assert row["automatic"] is True and row["evidence"]["boot_time"] > row["evidence"]["last_activity"]
