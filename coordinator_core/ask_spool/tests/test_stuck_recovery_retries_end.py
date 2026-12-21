"""A launched recovery whose work landed retires, a recovery that keeps waiting is retried hourly, and an idle tick leaves a held repo alone."""

from __future__ import annotations

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.benchmarks import predecessor_never_cleared_replay as replay
from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import HOLD_MARKER_PARTS

pytestmark = pytest.mark.cadence


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _launched(tmp_path, monkeypatch, **stamp):
    """A minted recovery with an unconfirmed launch on record, due now."""
    fx = replay.build(tmp_path / "repo", monkeypatch, fire_fails=True)
    replay.drain_once(fx)
    path = record.entry_path(str(fx.root), fx.sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "fire_indeterminate": True, **stamp}, payload)
    monkeypatch.setattr(drain, "_reconciled_fire", lambda *a, **k: {"state": "exited", "execution_started": False})
    return fx, path


def _with_receipt(fx, path):
    """An earlier launch receipt that names another event: launch evidence that never confirms this entry."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    header, _ = record.read_entry(path)
    drain._write_json_file(record_dir(fx.root, header["run_id"]) / "recovery-launch.jsonl",
                           {"fire_id": "old-fire", "recovery_event": {"other": True}})


@pytest.mark.parametrize("live", [False, True])
def test_a_launched_recovery_whose_work_landed_retires_unless_its_run_is_live(tmp_path, monkeypatch, live):
    fx, path = _launched(tmp_path, monkeypatch)
    _with_receipt(fx, path)
    monkeypatch.setattr(drain, "recovery_obstruction", lambda *a, **k: ("terminal", "landed: landed@aaaaaaaaaaaa"))
    monkeypatch.setattr(drain, "_own_run_live", lambda *a: live)
    replay.drain_once(fx)

    _, current = replay.entry(fx)
    assert (current.get("recovery_retired") == "landed: landed@aaaaaaaaaaaa") is not live
    assert (fx.sid in drain._owed_fires(str(fx.root))) is live
    assert fx.fire.calls == 1


def test_another_stop_keeps_a_launched_recovery(tmp_path, monkeypatch):
    fx, path = _launched(tmp_path, monkeypatch)
    _with_receipt(fx, path)
    monkeypatch.setattr(drain, "recovery_obstruction", lambda *a, **k: ("terminal", "abandoned"))
    monkeypatch.setattr(drain, "_own_run_live", lambda *a: False)
    replay.drain_once(fx)

    _, current = replay.entry(fx)
    assert "recovery_retired" not in current and "abandoned" in current["recovery_wait"]["cause"]


@pytest.mark.parametrize("attempts, least, most", [(3, 1, drain.FIRE_RETRY_MAX_S), (1114, drain.PREDECESSOR_BACKOFF_MAX_S, drain.PREDECESSOR_BACKOFF_MAX_S)])
def test_a_recovery_past_the_hold_cap_is_retried_hourly(tmp_path, monkeypatch, attempts, least, most):
    fx, path = _launched(tmp_path, monkeypatch, fire_attempts=attempts, next_attempt_at=0)
    monkeypatch.setattr(drain, "_reconciled_fire", lambda *a, **k: None)
    now = 2_000_000_000.0
    drain._fire_recovery(fx.root, fx.sid, path, lambda *a, **k: pytest.fail("no launch"), now)

    header, _ = record.read_entry(path)
    assert header["fire_attempts"] == attempts + 1 and least <= header["next_attempt_at"] - now <= most


def test_an_idle_tick_reads_nothing_of_a_held_repo(tmp_path, monkeypatch):
    fx, _ = _launched(tmp_path, monkeypatch)
    root, kicked = str(fx.root), []
    drain._owe_fire(root, fx.sid, 0.0)
    assert drain.held_tick([root], kicked.append) is True and len(kicked) == 1
    marker = fx.root.joinpath(*HOLD_MARKER_PARTS)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    monkeypatch.setattr(drain, "_owed_fires", lambda *a: pytest.fail("a held repo was read"))
    assert drain.held_tick([root], kicked.append) is False and len(kicked) == 1


def test_an_owed_retry_that_waits_for_a_quiet_window_kicks_nothing(tmp_path, monkeypatch):
    from coordinator_core import quiet_window

    fx, _ = _launched(tmp_path, monkeypatch, fire_attempts=2)
    drain._owe_fire(str(fx.root), fx.sid, 0.0)
    monkeypatch.setattr(quiet_window, "held", lambda *a, **k: {"reason": "test"})
    kicked = []
    assert drain.held_tick([str(fx.root)], kicked.append) is True and kicked == []
