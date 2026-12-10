"""A token record minted inside the warm engine names an engine process, not a launcher: its pid is a stale
hold, while a live pid with a different launcher_id (or a legacy record) still holds the run."""

from __future__ import annotations

import json
import multiprocessing
import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import run_token

SCRIPT = "a.mjs"
RUN = "ask-1"


def _sleep() -> None:
    time.sleep(60)


@pytest.fixture()
def live_child():
    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(target=_sleep, daemon=True)
    proc.start()
    try:
        yield proc.pid
    finally:
        proc.terminate()
        proc.join(5)


def _rewrite(repo, **fields) -> None:
    path = run_token._record_path(repo, RUN)
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(fields)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_a_live_pool_worker_pid_with_warm_server_route_is_a_stale_hold(tmp_path, live_child) -> None:
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, RUN, SCRIPT, session_id="engine")
    _rewrite(tmp_path, launcher_pid=live_child, minted_route="warm_server")
    run_token.mint(tmp_path, RUN, SCRIPT, session_id="second", carry_prior=True, launcher_pid=os.getppid())


def test_a_mint_under_the_warm_server_route_records_no_pid_even_when_one_is_passed(tmp_path, monkeypatch) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_EXECUTION_ROUTE", "warm_server")
    run_token.mint(tmp_path, RUN, SCRIPT, launcher_pid=os.getppid())
    record = json.loads(run_token._record_path(tmp_path, RUN).read_text(encoding="utf-8"))
    assert "launcher_pid" not in record and record["minted_route"] == "warm_server"


def test_a_different_live_launcher_id_still_holds_the_run(tmp_path, live_child) -> None:
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, RUN, SCRIPT, session_id="holder")
    _rewrite(tmp_path, launcher_pid=live_child, minted_route="warm_server", launcher_id="resume-ask-1-aaaa")
    with pytest.raises(run_token.RunInFlight):
        run_token.mint(tmp_path, RUN, SCRIPT, carry_prior=True, launcher_id="resume-ask-1-bbbb", launcher_pid=os.getppid())


def test_a_legacy_record_with_a_live_pid_and_no_route_still_holds_the_run(tmp_path, live_child) -> None:
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, RUN, SCRIPT, session_id="holder", launcher_pid=live_child)
    with pytest.raises(run_token.RunInFlight):
        run_token.mint(tmp_path, RUN, SCRIPT, carry_prior=True, launcher_pid=os.getppid())
