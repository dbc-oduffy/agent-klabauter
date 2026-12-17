"""A `halted` run whose owner session is still live names `dispatch.resume_paused` in the start refusal and the spool notices."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ask_spool import notice
from coordinator_core.ops.dispatch_emit import halted_run, minted_run, run_exit
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests import _stranded_run_fixture as fixture
from coordinator_core.warm import live_runs

RESUME = f'coordinator-invoke dispatch.resume_paused \'{{"run_id":"{fixture.RUN}"}}\''


@pytest.fixture
def halted_root(tmp_path, monkeypatch):
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    root = tmp_path / "repo"
    root.mkdir()
    fixture.seed(root, "status-absent-run-failed")
    rd = record_dir(root, fixture.RUN)
    fixture._rewrite(rd, lambda m: m.update(status=halted_run.STATUS_HALTED))
    (rd / "run-stage.json").write_text(json.dumps({"stage": "staged", "session_id": "live-owner"}), encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def test_a_halted_run_with_a_live_owner_session_resumes(halted_root):
    assert run_exit.working_exit(halted_root, fixture.RUN) == {"call": "resume", "command": RESUME}


def test_a_resumed_run_with_a_live_owner_session_still_has_no_exit(halted_root):
    assert halted_run.mark_resumed(record_dir(halted_root, fixture.RUN))
    assert run_exit.working_exit(halted_root, fixture.RUN) == {"call": "none", "command": ""}


def test_a_live_fire_still_has_no_exit_for_a_halted_run(halted_root, monkeypatch):
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert run_exit.working_exit(halted_root, fixture.RUN)["call"] == "none"


def test_the_start_refusal_names_resume_paused_with_the_full_run_id(halted_root):
    out = minted_run._handler({"run_id": fixture.RUN, "action": "start"}, halted_root)
    assert out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert f"working call: {RESUME}" in out["refusal"]


def test_the_unstarted_notice_names_resume_paused_not_nothing_to_start(halted_root):
    line = notice._line({"status": "unstarted", "run_id": fixture.RUN}, str(halted_root))
    assert RESUME in line and "nothing to start" not in line


def test_the_minted_spool_notice_names_resume_paused_not_nothing_to_start(halted_root):
    line = notice._line({"spool_id": "08d69ddf6cd17e92", "run_id": fixture.RUN}, str(halted_root))
    assert RESUME in line and "nothing to start" not in line


def test_a_landed_run_keeps_the_nothing_to_start_notice(halted_root):
    rd = record_dir(halted_root, fixture.RUN)
    assert halted_run.mark_landed(rd, "b" * 40)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    line = notice._line({"spool_id": "08d69ddf6cd17e92", "run_id": fixture.RUN}, str(halted_root))
    assert "nothing to start" in line and "resume_paused" not in line
