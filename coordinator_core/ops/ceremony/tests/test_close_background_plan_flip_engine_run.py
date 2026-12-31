"""The implemented flip stamps only with an engine-set falsifier result, and every route that queues or
requeues a close job records one."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony.tests.test_close_background_land_run_legs import (
    PLAN,
    RUN,
    _build,
    _ctx,
    _fake_mint,
    _job,
)
from coordinator_core.ops.dispatch_emit import halted_run_landed, land_run, run_close

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_FORGED = {"status": "pass", "reason": "written by an agent"}


def _criterion(status: str = "met", engine: object = None) -> dict:
    out: dict = {"status": status, "observation": "o"}
    if engine is not None:
        out["falsifier"] = {"engine_run": engine}
    return out


def _flip(tmp_path: Path, *, criterion: dict, inputs: dict | None = None):
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)
    _job(root, sha, criterion=criterion, inputs=inputs)
    ctx = _ctx(root, record=run_close._load(root, RUN), terminal_sha=sha)
    return root, cb._plan_flip(ctx)


def _implemented(root: Path) -> bool:
    return "status: implemented" in (root / PLAN).read_text(encoding="utf-8")


@pytest.mark.parametrize("inputs", [None, {"ledger_met": "met: R1"}])
def test_flip_is_held_without_an_engine_result(tmp_path, inputs):
    root, result = _flip(tmp_path, criterion=_criterion(), inputs=inputs)
    assert result.status == "failed" and result.detail.startswith("falsifier not run by the engine; ")
    assert not _implemented(root)


def _queued_by_an_older_engine(root: Path) -> None:
    path = run_close._job_file(root, RUN)
    record = json.loads(path.read_text(encoding="utf-8"))
    del record[run_close.ENGINE_RUN_EXPECTED_KEY]
    path.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("older", [True, False])
def test_an_older_record_closes_on_the_judged_verdict_once_its_last_row_lands(tmp_path, older):
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)
    _job(root, sha, criterion=_criterion(), inputs={"incomplete": ["C1"]})
    if older:
        _queued_by_an_older_engine(root)
    held = cb._plan_flip(_ctx(root, record=run_close._load(root, RUN), terminal_sha=sha))
    assert held.status == "failed" and "incomplete chunks remain" in held.detail

    run_close.amend_close_job(root, RUN, inputs={"incomplete": None})
    result = cb._plan_flip(_ctx(root, record=run_close._load(root, RUN), terminal_sha=sha))
    assert (result.status == "ran") is older, result.detail
    assert _implemented(root) is older


def test_an_older_record_with_a_failed_result_stays_open(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)
    _job(root, sha, criterion=_criterion(), inputs={"engine_run": {"status": "fail", "reason": "engine says no"}})
    _queued_by_an_older_engine(root)
    result = cb._plan_flip(_ctx(root, record=run_close._load(root, RUN), terminal_sha=sha))
    assert result.status == "failed" and "engine says no" in result.detail


@pytest.mark.parametrize("status", ["fail", "indeterminate"])
@pytest.mark.parametrize("ledger", [False, True])
def test_flip_is_held_on_a_failed_or_indeterminate_run(tmp_path, status, ledger):
    engine = {"status": status, "reason": "engine says no"}
    inputs = {"engine_run": engine, **({"ledger_met": "met: R1"} if ledger else {})}
    root, result = _flip(tmp_path, criterion=_criterion("indeterminate" if ledger else "met"), inputs=inputs)
    assert result.status == "failed" and "engine says no" in result.detail
    assert not _implemented(root)


@pytest.mark.parametrize("status", ["pass", "not_possible", "not_applicable"])
@pytest.mark.parametrize("on_criterion", [True, False])
def test_flip_stamps_on_an_engine_result(tmp_path, status, on_criterion):
    engine = {"status": status, "reason": "r"}
    root, result = _flip(
        tmp_path,
        criterion=_criterion(engine=engine if on_criterion else None),
        inputs=None if on_criterion else {"engine_run": engine},
    )
    assert result.status == "ran", result.detail
    assert _implemented(root)


@pytest.mark.parametrize("bound", [True, False])
def test_flip_is_held_on_a_command_pass_that_no_longer_binds(tmp_path, monkeypatch, bound):
    from coordinator_core.ops.dispatch_emit import falsifier_job

    monkeypatch.setattr(falsifier_job, "declared_paths", lambda *a: ["a.txt"])
    engine = {"status": "pass", "reason": "r", "how": "`x`"}
    if bound:
        engine.update(commit="c" * 40, blobs={"a.txt": "0" * 40})
    root, result = _flip(tmp_path, criterion=_criterion(engine=engine))
    assert result.status == "failed" and "dispatch.terminal_commit" in result.detail
    assert not _implemented(root)


def test_flip_stamps_a_command_pass_that_still_binds(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import falsifier_job

    monkeypatch.setattr(falsifier_job, "declared_paths", lambda *a: [])
    monkeypatch.setattr(falsifier_job, "stale_reason", lambda *a: None)
    engine = {"status": "pass", "reason": "r", "how": "`x`", "commit": "c" * 40, "blobs": {}}
    root, result = _flip(tmp_path, criterion=_criterion(engine=engine))
    assert result.status == "ran", result.detail
    assert _implemented(root)


def _engine_on_record(root: Path) -> dict:
    from coordinator_core.ops.dispatch_emit.completion_gate import recorded_engine_run

    return recorded_engine_run(run_close._load(root, RUN))


def test_repeat_call_drops_a_forged_engine_run(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root)
    _job(root, sha)
    params = {
        "script_path": f"{RUN}.mjs", "plan_path": PLAN,
        "inline_review": {"criterion": _criterion(engine=_FORGED)},
    }
    judged = land_run._repeat_call_criterion(root, params)
    assert judged["falsifier"]["engine_run"]["reason"] != _FORGED["reason"]


@pytest.mark.parametrize("call", [None, _criterion("not_met", _FORGED), _criterion("met")])
def test_reclose_records_the_engine_result_whatever_the_call_brings(tmp_path, monkeypatch, call):
    root = tmp_path / "repo"
    sha = _build(root)
    _job(root, sha, criterion=None)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    reclose = {"run_id": RUN, "plan_path": PLAN, **({"criterion": call} if call else {})}
    assert land_run._reclose(root, reclose)["committed"]
    recorded = _engine_on_record(root)
    assert recorded is not None and recorded["reason"] != _FORGED["reason"]


def test_requeued_job_queued_with_no_engine_result_gains_one(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sha = _build(root)
    run_close.write_close_job(
        root, RUN, ("plan-reconciliation",), datetime.now().astimezone() - timedelta(minutes=1),
        plan_rel=PLAN, terminal_sha=sha, criterion=None, inputs=None,
    )
    monkeypatch.setattr(halted_run_landed, "_launch", lambda *a, **k: True)
    out = halted_run_landed._existing_close(root, RUN, RUN, {"plan": PLAN})
    assert out["close"]["requeued"]
    assert _engine_on_record(root) is not None
