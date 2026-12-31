"""A native handoff and its recovery own at most one launch input."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.hooks.tests.test_native_workflow_recipient import (
    SID, _owner_start, _submitted, child, private, repo,  # noqa: F401
)
from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate, minted_run
from coordinator_core.session.core import session_identity_override, warm_served_request


@pytest.fixture
def ready(repo, private, monkeypatch):
    monkeypatch.setattr(auto_resume_gate, "since", lambda: time.time() - 36000)
    run_id, spill = _submitted(repo, private, monkeypatch)
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 0
    return run_id


@pytest.fixture
def ordinary(repo, ready):
    # A first submission without a Workflow tool id already qualified before native recovery.
    sub = repo / ask_contract.RUN_DIR_ROOT / ready / "submission.json"
    obj = json.loads(sub.read_bytes())
    obj.update(tool_use_id=None, transcript_path=None)
    sub.write_text(json.dumps(obj), encoding="utf-8")
    return ready


def _sweep(root, fire, after=904):
    return drain._sweep_minted_never_launched(str(root), time.time() + after, fire=fire)


def _lost(answer):
    assert not answer["ok"]
    assert "start" in answer["refusal"].lower()
    assert not any(answer.get(key) for key in ("script_path", "fire_args", "fire_params", "next_action"))


def test_owner_then_recovery(repo, ordinary):
    assert _owner_start(repo, ordinary)["ok"]
    calls = []
    result = _sweep(repo, lambda *args: calls.append(1))
    assert not calls and result["refired"] == 0


def test_recovery_then_owner(repo, ordinary):
    result = _sweep(repo, lambda *args: {"fire_id": "offline", "state": "running"})
    assert result["refired"] == 1
    _lost(_owner_start(repo, ordinary))


def test_owner_during_recovery(repo, ordinary):
    entered, release = Event(), Event()

    def run(root, run_id):
        assert run_id == ordinary
        entered.set()
        assert release.wait(4)
        return {"fire_id": "offline", "state": "running"}

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_sweep, repo, run)
        try:
            assert entered.wait(4)
            _lost(_owner_start(repo, ordinary))
        finally:
            release.set()
        assert result.result()["refired"] == 1
    _lost(_owner_start(repo, ordinary))


def test_recovery_checks_again_when_the_owner_won_after_inspection(repo, ordinary, monkeypatch):
    entered, release = Event(), Event()
    actual = drain._superseding_run
    fires = []

    def before_claim(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        return actual(*args, **kwargs)

    monkeypatch.setattr(drain, "_superseding_run", before_claim)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_sweep, repo, lambda *args: fires.append(1))
        try:
            assert entered.wait(4)
            assert _owner_start(repo, ordinary)["ok"]
        finally:
            release.set()
        assert result.result()["refired"] == 0 and not fires


@pytest.mark.parametrize("step", ["_start", "start_args"])
def test_supersession_wins_during_owner_admission(repo, ordinary, monkeypatch, step):
    prepare = getattr(minted_run, step)

    def paused(*args, **kwargs):
        if step == "start_args":
            result = prepare(*args, **kwargs)
            assert result["ok"]
        assert drain._close_never_launched(repo, ordinary, "superseded by warp-new", bound_sizing=True)
        return result if step == "start_args" else prepare(*args, **kwargs)

    monkeypatch.setattr(minted_run, step, paused)
    _lost(_owner_start(repo, ordinary))
    rd = ask_contract.record_dir(repo, ordinary)
    assert not (rd / "never-launched.json").exists()
    assert not ask_contract.read_run_stage(repo, ordinary).get("driver_session_ids")


def test_a_close_without_a_script_cannot_retire_an_owner_start(repo, ordinary):
    assert _owner_start(repo, ordinary)["ok"]
    assert not drain._close_never_launched(repo, ordinary, "sweep", bound_sizing=False)
    assert ask_contract.read_run_stage(repo, ordinary)["stage"] == "minted"
    assert not (ask_contract.record_dir(repo, ordinary) / "halted.json").exists()


def test_supersession_rechecks_a_late_hold(repo, ordinary, monkeypatch):
    rd = ask_contract.record_dir(repo, ordinary)

    def held(*args):
        (rd / "held.json").write_bytes(b"unreadable")
        return "warp-new"

    monkeypatch.setattr(drain, "_superseding_run", held)
    assert _sweep(repo, lambda *a: pytest.fail("held"))["closed"] == 0
    assert not (rd / "never-launched.json").exists()
    assert not (rd / "halted.json").exists()


@pytest.mark.parametrize("failed", [False, True])
def test_recovery_completes_only_its_own_reservation(repo, ordinary, failed):
    path = ask_contract.record_dir(repo, ordinary) / "never-launched.json"
    newer = {"starting": "unknown", "claimed_at": time.time() + 1}

    def replaced(*args):
        assert json.loads(path.read_bytes())["starting"] == "recovery"
        path.write_text(json.dumps(newer), encoding="utf-8")
        if failed:
            raise OSError("fixture")
        return {"state": "running", "fire_id": "fixture"}

    result = _sweep(repo, replaced)
    assert result["refired"] == int(not failed)
    assert json.loads(path.read_bytes()) == newer


@pytest.mark.parametrize("outcome", ["started", "failed", "replaced"])
def test_completion_outlives_the_durable_lock_wait(repo, ordinary, outcome):
    rd = ask_contract.record_dir(repo, ordinary)
    path = rd / "never-launched.json"
    locked, release = Event(), Event()
    other = {"starting": "unknown", "owner": "other"}

    def holder():
        with ask_contract.run_stage_section(rd):
            if outcome == "replaced":
                path.write_text(json.dumps(other), encoding="utf-8")
            locked.set()
            assert release.wait(6)

    with ThreadPoolExecutor(max_workers=1) as pool:
        attempts = []

        def launch(*args):
            attempts.append(pool.submit(holder))
            assert locked.wait(3)
            if outcome == "failed":
                raise OSError("offline")
            return {"state": "running", "fire_id": "first"}

        try:
            result = _sweep(repo, launch)
            state = json.loads(path.read_bytes())
        finally:
            release.set()
        assert len(attempts) == 1
        attempts[0].result()
    assert result["refired"] == int(outcome != "failed")
    if outcome == "replaced":
        assert state == other
    elif outcome == "failed":
        assert not state.get("starting") and state["fire_failed"] and state["fire_next_at"] > time.time()
    else:
        assert state["fired"] == "first"


def test_known_failure_before_execution_releases_the_start(repo, ordinary):
    def failed(*args):
        return {"fire_id": "offline", "state": "exited", "execution_started": False}

    assert _sweep(repo, failed)["refired"] == 0
    assert _owner_start(repo, ordinary)["ok"]


def test_an_indeterminate_start_never_hands_out_a_second_input(repo, ordinary):
    class SpawnIndeterminate(Exception):
        pass

    def unknown(*args):
        raise SpawnIndeterminate()

    assert _sweep(repo, unknown)["refired"] == 0
    _lost(_owner_start(repo, ordinary))


def test_second_explicit_call_cannot_launch_the_handoff_twice(repo, ready):
    assert _owner_start(repo, ready)["ok"]
    _lost(_owner_start(repo, ready))


def test_a_caller_without_a_session_cannot_leave_the_run_for_a_second_start(repo, ordinary):
    with warm_served_request(), session_identity_override(None):
        result = minted_run._handler({"run_id": ordinary, "action": "start"}, repo)
    assert result["ok"]
    calls = []
    assert _sweep(repo, lambda *args: calls.append(1))["refired"] == 0
    assert not calls
    _lost(_owner_start(repo, ordinary))


def test_unwritable_driver_does_not_grant_a_second_start(repo, ordinary, monkeypatch):
    def error(*args, **kwargs):
        raise OSError("driver unavailable")

    monkeypatch.setattr(ask_contract, "record_driver_session_at", error)
    first = _owner_start(repo, ordinary)
    assert first["ok"]
    assert _sweep(repo, lambda *args: pytest.fail("second launch"))["refired"] == 0
    _lost(_owner_start(repo, ordinary))


def test_during_an_owner_start_a_second_reader_gets_no_input(repo, ordinary, monkeypatch):
    entered, release = Event(), Event()
    attach = minted_run.attach_fire_params

    def claimed(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        return attach(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(minted_run, "attach_fire_params", claimed)
        first = pool.submit(_owner_start, repo, ordinary)
        try:
            assert entered.wait(4)
            assert _sweep(repo, lambda *args: pytest.fail("second launch"))["refired"] == 0
            _lost(_owner_start(repo, ordinary))
        finally:
            release.set()
        assert first.result()["ok"]
