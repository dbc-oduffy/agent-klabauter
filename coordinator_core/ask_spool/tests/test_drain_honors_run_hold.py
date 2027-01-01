"""ask_spool.drain: both recovery gates read run.hold, a late hold stops the launch, and a possibly-started fire goes to reconcile."""

from __future__ import annotations

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool import record as spool
from coordinator_core.benchmarks import predecessor_never_cleared_replay as replay
from coordinator_core.ops.dispatch_emit import run_hold, unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    SIZING,
    _now,
    _run,
    _stamp,
    mail,
    repo,
)

pytestmark = pytest.mark.complete

HALT = {"status": "halted", "halted": "minted_without_dispatch", "reason": "never dispatched"}


def _hold(root, run_id: str) -> None:
    run_hold.write_hold(
        record_dir(root, run_id),
        run_hold.HeldRun(holder_session="sess-9", pm_turn_ref="turn-4", release_condition="PM says go", held_at="2026-12-09T00:00:00Z"),
    )


@pytest.fixture
def settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _minted_debt(tmp_path, monkeypatch):
    fx = replay.build(tmp_path / "repo", monkeypatch, fire_fails=True)
    replay.drain_once(fx)
    suffix, header = replay.entry(fx)
    assert suffix == spool.MINTED_SUFFIX and fx.fire.calls == 1
    return fx, header


def test_the_gate_returns_the_typed_held_kind_for_a_hold_on_either_run_and_a_late_hold(repo) -> None:
    now = _now()
    predecessor = f"ask-{_stamp(now - 7200, 'aaaaaa')}"
    _run(repo, predecessor, now=now, stage="halted", marker=HALT)
    successor = f"ask-{_stamp(now - 600, 'cccccc')}"
    _run(repo, successor, now=now, stage="minted")

    assert drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor) is None
    _hold(repo, successor)
    kind, why = drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor)
    assert kind == drain.HELD_KIND and kind != "terminal" and successor in why
    run_hold.clear_hold(record_dir(repo, successor))
    assert drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor) is None
    _hold(repo, predecessor)
    kind, why = drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor)
    assert kind == drain.HELD_KIND and predecessor in why and "sess-9" in why


def test_a_terminal_stop_on_the_successor_outranks_a_hold_on_the_predecessor(repo) -> None:
    now = _now()
    predecessor = f"ask-{_stamp(now - 7200, 'aaaaaa')}"
    _run(repo, predecessor, now=now, stage="halted", marker=HALT)
    successor = f"ask-{_stamp(now - 600, 'cccccc')}"
    _run(repo, successor, now=now, stage="landed")
    _hold(repo, predecessor)

    assert drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor)[0] == "terminal"


@pytest.mark.parametrize("which", ["predecessor", "successor"])
def test_the_real_drain_never_launches_a_held_predecessor_or_successor(settings_home, tmp_path, monkeypatch, which) -> None:
    fx, header = _minted_debt(tmp_path, monkeypatch)
    _hold(fx.root, replay.PREDECESSOR if which == "predecessor" else header["run_id"])
    fires = fx.fire.calls

    replay.drain_once(fx, jump=True)
    replay.drain_once(fx, jump=True)

    assert fx.fire.calls == fires
    _, after = replay.entry(fx)
    assert not after.get("recovery_retired"), "a held run waits: a retired entry would never start after the hold is lifted"


def test_a_hold_set_between_the_two_drain_gates_stops_the_launch_at_the_second(settings_home, tmp_path, monkeypatch) -> None:
    fx, _ = _minted_debt(tmp_path, monkeypatch)
    fires, real, seen = fx.fire.calls, unlanded_ask._fresh_stop, []

    def hold_after_first_gate(root, run_id, summary):
        stop = real(root, run_id, summary)
        if run_id == replay.PREDECESSOR:
            seen.append(stop)
            if len(seen) == 1:
                _hold(fx.root, replay.PREDECESSOR)
        return stop

    monkeypatch.setattr(unlanded_ask, "_fresh_stop", hold_after_first_gate)
    replay.drain_once(fx, jump=True)

    assert seen[0] is None and unlanded_ask.HELD in seen[1:]
    assert fx.fire.calls == fires
    assert replay.entry(fx)[1].get("recovery_retired")


def test_a_fire_that_may_have_started_is_never_recorded_cancelled_held(settings_home, tmp_path, monkeypatch) -> None:
    fx, _ = _minted_debt(tmp_path, monkeypatch)
    path = spool.entry_path(str(fx.root), fx.sid, spool.MINTED_SUFFIX)
    stored, payload = spool.read_entry(path)
    drain._rewrite(path, {**stored, "fire_indeterminate": True}, payload)
    _hold(fx.root, replay.PREDECESSOR)
    fires = fx.fire.calls

    replay.drain_once(fx, jump=True)

    _, after = replay.entry(fx)
    assert fx.fire.calls == fires
    assert not after.get("recovery_retired") and after.get("fire_indeterminate")


def _corrupt(root, run_id: str, how: str) -> None:
    path = record_dir(root, run_id) / run_hold.HELD_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    if how == "malformed-json":
        path.write_text("{not json", encoding="utf-8")
    elif how == "directory":
        path.mkdir()
    else:
        path.write_bytes(b'{"holder_session": "\xff\xfe"}')


@pytest.mark.parametrize("how", ["malformed-json", "directory", "invalid-utf8"])
def test_an_unreadable_hold_is_a_typed_retryable_obstruction_on_either_run(repo, how) -> None:
    now = _now()
    predecessor = f"ask-{_stamp(now - 7200, 'aaaaaa')}"
    _run(repo, predecessor, now=now, stage="halted", marker=HALT)
    successor = f"ask-{_stamp(now - 600, 'cccccc')}"
    _run(repo, successor, now=now, stage="minted")

    _corrupt(repo, successor, how)
    kind, why = drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor)
    assert kind == drain.HOLD_UNREADABLE_KIND
    assert kind not in drain._STOP_KINDS and successor in why
    assert drain._predecessor_terminal(repo, successor, 0.0) is None

    path = record_dir(repo, successor) / run_hold.HELD_FILE
    path.rmdir() if how == "directory" else path.unlink()
    assert drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor) is None
    _corrupt(repo, predecessor, how)
    assert drain.recovery_obstruction(repo, predecessor, SIZING, successor=successor)[0] == drain.HOLD_UNREADABLE_KIND


@pytest.mark.parametrize("how", ["malformed-json", "directory", "invalid-utf8"])
def test_the_real_drain_never_launches_or_retires_on_an_unreadable_hold_and_the_gate_passes_after_it_clears(
    settings_home, tmp_path, monkeypatch, how
) -> None:
    fx, _ = _minted_debt(tmp_path, monkeypatch)
    _corrupt(fx.root, replay.PREDECESSOR, how)
    fires = fx.fire.calls

    replay.drain_once(fx, jump=True)
    replay.drain_once(fx, jump=True)

    assert fx.fire.calls == fires
    _, after = replay.entry(fx)
    assert not after.get("recovery_retired") and not after.get("disposition")

    path = record_dir(fx.root, replay.PREDECESSOR) / run_hold.HELD_FILE
    path.rmdir() if how == "directory" else path.unlink()
    assert drain.recovery_obstruction(fx.root, replay.PREDECESSOR, replay.SIZING) is None


def test_an_absent_hold_file_lets_the_drain_gate_pass(repo) -> None:
    now = _now()
    predecessor = f"ask-{_stamp(now - 7200, 'aaaaaa')}"
    _run(repo, predecessor, now=now, stage="halted", marker=HALT)

    assert not (record_dir(repo, predecessor) / run_hold.HELD_FILE).exists()
    assert drain.recovery_obstruction(repo, predecessor, SIZING) is None


def test_clearing_the_hold_lets_the_drain_gate_pass_again(settings_home, tmp_path, monkeypatch) -> None:
    fx, _ = _minted_debt(tmp_path, monkeypatch)
    _hold(fx.root, replay.PREDECESSOR)
    assert drain.recovery_obstruction(fx.root, replay.PREDECESSOR, replay.SIZING)[0] == drain.HELD_KIND

    run_hold.clear_hold(record_dir(fx.root, replay.PREDECESSOR))

    assert drain.recovery_obstruction(fx.root, replay.PREDECESSOR, replay.SIZING) is None


def test_an_unreadable_hold_is_never_counted_toward_the_predecessor_cap(settings_home, tmp_path, monkeypatch) -> None:
    fx, _ = _minted_debt(tmp_path, monkeypatch)
    _corrupt(fx.root, replay.PREDECESSOR, "malformed-json")
    fires = fx.fire.calls

    for _ in range(drain.PREDECESSOR_HOLD_CAP + 3):
        replay.drain_once(fx, jump=True)

    _, after = replay.entry(fx)
    assert fx.fire.calls == fires
    assert not after.get("recovery_retired") and not after.get("disposition")


def test_a_predecessor_retired_for_the_mint_is_no_stop_for_that_mint_only(repo) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    now = _now()
    predecessor = f"ask-{_stamp(now - 7200, 'aaaaaa')}"
    successor = f"ask-{_stamp(now - 600, 'cccccc')}"
    other = f"ask-{_stamp(now - 500, 'dddddd')}"
    marker = {"status": "superseded", "superseded_evidence": {"kind": halted_run.SUPERSEDED_BY_SUCCESSOR, "successor": successor}}
    _run(repo, predecessor, now=now, stage="halted", marker=marker)
    assert drain._predecessor_terminal(repo, predecessor, 0.0, successor) is None
    assert drain._predecessor_terminal(repo, predecessor, 0.0, other) == "superseded"
    assert drain._predecessor_terminal(repo, predecessor, 0.0) == "superseded"
