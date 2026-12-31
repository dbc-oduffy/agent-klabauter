"""A halted run the engine resumes by itself really launches, under its holds, its date and the box's free memory.

Every run here is made up. `replay` builds the minted entry; each test then moves the records as the mint does."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.benchmarks import unclearable_recovery_replay as replay
from coordinator_core.benchmarks.unclearable_recovery_replay import PREDECESSOR, RUN, WITNESS_VOID
from coordinator_core.ops.dispatch_emit import auto_resume_gate, halt_resume_record
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

HOLD = (".coordinator-local", "automatic-recovery.hold")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    _switched_on(tmp_path, "2026-12-24T00:00:00Z")


def _switched_on(tmp_path, moment: str) -> None:
    path = (tmp_path / "settings-home").joinpath(*auto_resume_gate.SINCE_PARTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"since": moment}), encoding="utf-8")


class _StampingFire(replay.Fire):
    """Leaves the stage record a started fire leaves."""

    def __call__(self, repo, run_id):
        replay.write_stage(repo, run_id, "staged")
        return super().__call__(repo, run_id)


def _entry_path(fx) -> str:
    return record.entry_path(str(fx.root), fx.sid, record.MINTED_SUFFIX)


def _marker(fx, run_id: str) -> dict:
    return json.loads((replay._record_dir(fx.root, run_id) / "halted.json").read_text(encoding="utf-8"))


def _same_run(tmp_path, monkeypatch, *, halted_at: str = "2026-12-25T01:00:00+00:00"):
    """The mint re-armed the halted run itself: `resumed`, staged, its launch parked, the marker sealed in the entry."""
    root = replay.make_root(tmp_path / "repo", monkeypatch)
    fx = replay.mint_entry(root, monkeypatch)
    rd = replay._record_dir(root, RUN)
    marker = {**_marker(fx, RUN), "status": "resumed", "halted_at": halted_at}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    replay.write_stage(root, RUN, "staged")
    header, payload = record.read_entry(_entry_path(fx))
    key = json.loads(payload)["tool_use_id"]
    halt_resume_record.stage_refire_record(rd, header["script_path"], "launcher", None, time.time(), key)
    sealed = hashlib.sha256((rd / "halted.json").read_bytes()).hexdigest()
    drain._rewrite(_entry_path(fx), {**header, "recovery_resumed_sha256": sealed}, payload)
    return fx


def _new_run(tmp_path, monkeypatch, *, named: str = RUN, halted_at: str = "2026-12-25T01:00:00+00:00"):
    """The mint made a new run: the old one is superseded and names `named`."""
    root = replay.make_root(tmp_path / "repo", monkeypatch)
    fx = replay.mint_entry(root, monkeypatch, predecessor=PREDECESSOR)
    marker = {**_marker(fx, PREDECESSOR), "status": "superseded", "superseded_evidence": {"successor": named}, "halted_at": halted_at}
    (replay._record_dir(root, PREDECESSOR) / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    replay.write_stage(root, RUN, "minted")
    submission = root / RUN_DIR_ROOT / RUN / "submission.json"
    submission.parent.mkdir(parents=True, exist_ok=True)
    submission.write_text(json.dumps({"run_id": RUN, "spool_id": fx.sid}), encoding="utf-8")
    (replay._record_dir(root, RUN) / "run.json").write_text(json.dumps({"resumed_from": PREDECESSOR}), encoding="utf-8")
    fx.fire = _StampingFire()
    return fx


BUILDS = pytest.mark.parametrize("build", [_same_run, _new_run], ids=["same_run", "new_run"])


@BUILDS
def test_the_recovery_launches_exactly_once(tmp_path, monkeypatch, build):
    fx = build(tmp_path, monkeypatch)
    replay.drain_once(fx)
    header = replay.entry(fx)
    assert fx.fire.calls == 1 and header["fired"] == "fire-1" and "recovery_retired" not in header
    for _ in range(3):
        fx.clock += 7200.0
        drain.run(str(fx.root), fire=fx.fire, now=fx.clock)
    assert fx.fire.calls == 1


@BUILDS
def test_it_launches_after_the_server_restarts_between_mint_and_gate(tmp_path, monkeypatch, build):
    """Nothing but the files on disk carries the proof: a fresh interpreter's module state judges the same entry."""
    fx = build(tmp_path, monkeypatch)
    script = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "from coordinator_core.ask_spool import drain, record\n"
        "h,p=record.read_entry(sys.argv[2])\n"
        "print(json.dumps(drain._recovery_gate(Path(sys.argv[1]),h,json.loads(p),successor=h['run_id'])))\n"
    )
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-c", script, str(fx.root), _entry_path(fx)], capture_output=True, text=True, timeout=60, check=False,
        cwd=str(replay.Path(replay.__file__).resolve().parents[2]),
    )
    assert out.returncode == 0, out.stderr[-600:]
    assert json.loads(out.stdout.splitlines()[-1]) is None


def test_a_marker_changed_after_the_mint_is_refused(tmp_path, monkeypatch):
    fx = _same_run(tmp_path, monkeypatch)
    path = replay._record_dir(fx.root, RUN) / "halted.json"
    path.write_text(json.dumps({**_marker(fx, RUN), "note": "another writer"}), encoding="utf-8")
    result = replay.run_case(fx)
    assert result["retired"] == WITNESS_VOID and fx.fire.calls == 0


def test_a_run_superseded_by_somebody_elses_run_is_refused(tmp_path, monkeypatch):
    fx = _new_run(tmp_path, monkeypatch, named=replay.OTHER_RUN)
    result = replay.run_case(fx)
    assert result["retired"] and fx.fire.calls == 0


def test_a_recovery_retired_without_a_launch_leaves_its_run_halted(tmp_path, monkeypatch):
    fx = _same_run(tmp_path, monkeypatch)
    monkeypatch.setattr(auto_resume_gate, "too_old", lambda *_: True)
    replay.drain_once(fx)
    assert fx.fire.calls == 0 and replay.entry(fx)["recovery_retired"] == auto_resume_gate.OLD_CAUSE
    assert _marker(fx, RUN)["status"] == "halted"


def _hold_repo(fx, run_id):
    path = fx.root.joinpath(*HOLD)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("held", encoding="utf-8")
    return path


def _hold_run(fx, run_id):
    path = replay._record_dir(fx.root, run_id) / "held.json"
    path.write_text(json.dumps({"holder_session": "s", "reason": "made-up", "held_at": "2026-12-25T00:00:00Z"}), encoding="utf-8")
    return path


def _hold_unreadable(fx, run_id):
    path = replay._record_dir(fx.root, run_id) / "held.json"
    path.write_text("{not json", encoding="utf-8")
    return path


@BUILDS
@pytest.mark.parametrize("hold", [_hold_repo, _hold_run, _hold_unreadable], ids=["repo", "run", "unreadable"])
def test_a_hold_set_after_the_mint_waits_and_lifting_it_launches(tmp_path, monkeypatch, build, hold):
    fx = build(tmp_path, monkeypatch)
    placed = hold(fx, RUN if build is _same_run else PREDECESSOR)
    for _ in range(3):
        replay.drain_once(fx, jump=True)
    header = replay.entry(fx)
    assert fx.fire.calls == 0 and "recovery_retired" not in header and replay.owed(fx)
    placed.unlink()
    for _ in range(3):
        if fx.fire.calls:
            break
        replay.drain_once(fx, jump=True)
    assert fx.fire.calls == 1


def test_a_hold_set_between_the_first_look_and_the_launch_is_seen(tmp_path, monkeypatch):
    fx = _same_run(tmp_path, monkeypatch)
    monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: _hold_repo(fx, run_id) and None)
    replay.drain_once(fx)
    assert fx.fire.calls == 0 and "recovery_retired" not in replay.entry(fx) and replay.owed(fx)


@BUILDS
def test_short_memory_waits_without_a_notice_and_starts_when_there_is_room(tmp_path, monkeypatch, build):
    fx = build(tmp_path, monkeypatch)
    room = ["memory: needs 4096 MB, free 900 MB"]
    monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: room[0] if room else None)
    for _ in range(3):
        replay.drain_once(fx)
    header = replay.entry(fx)
    assert fx.fire.calls == 0 and header["recovery_wait"] == {"owner": "box", "cause": room[0]}
    assert not header.get("fire_attempts") and replay.notices(fx) == []
    room.clear()
    replay.drain_once(fx)
    assert fx.fire.calls == 1


@pytest.mark.auto_resume_live
@BUILDS
@pytest.mark.parametrize("halted_at,fires", [("2026-12-23T23:59:59+00:00", 0), ("2026-12-24T00:00:00+00:00", 1)])
def test_only_work_that_stopped_after_the_switch_on_starts(tmp_path, monkeypatch, build, halted_at, fires):
    monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: None)
    fx = build(tmp_path, monkeypatch, halted_at=halted_at)
    for _ in range(3):
        fx.clock += 7200.0
        drain.run(str(fx.root), fire=fx.fire, now=fx.clock)
    assert fx.fire.calls == fires
    if not fires:
        assert replay.entry(fx)["recovery_retired"] == auto_resume_gate.OLD_CAUSE
        assert not [n for n in replay.notices(fx) if n.get("status") == "fire_failed"]  # the one list names it


def _run_records(root, run_id, *, halted, halted_at=None, resumed_from=None):
    rd = replay._record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    body = {"status": "halted", "halted": halted}
    if halted_at:
        body["halted_at"] = halted_at
    (rd / "halted.json").write_text(json.dumps(body), encoding="utf-8")
    (rd / "run.json").write_text(json.dumps({"resumed_from": resumed_from} if resumed_from else {}), encoding="utf-8")


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("kind", ["minted_without_dispatch", "minted_never_launched", "abandoned_at_staged", "abandoned", "orphaned", "died_mid_stage"])
def test_a_sweeps_fresh_halt_does_not_make_an_old_run_new(tmp_path, kind):
    """Seen on 25 December: runs of 13 December, halted by the sweep an hour before."""
    run = "warp-2026-12-13-made-up-20261213T211032-abcdef"
    _run_records(tmp_path, run, halted=kind, halted_at="2026-12-25T02:55:00+00:00")
    assert auto_resume_gate.too_old(tmp_path, run)


@pytest.mark.auto_resume_live
def test_a_run_that_never_ran_is_as_old_as_the_run_it_continues(tmp_path):
    old, dead, fresh = "ask-20261201T000000-aaaaaa", "ask-20261225T010000-bbbbbb", "ask-20261225T020000-cccccc"
    _run_records(tmp_path, old, halted="ledger-check", halted_at="2026-12-01T05:00:00+00:00")
    _run_records(tmp_path, dead, halted="minted_without_dispatch", halted_at="2026-12-25T01:10:00+00:00", resumed_from=old)
    _run_records(tmp_path, fresh, halted="ledger-check", halted_at="2026-12-25T02:10:00+00:00", resumed_from=old)
    assert auto_resume_gate.stopped_at(tmp_path, dead) == datetime(2026, 12, 1, 5, tzinfo=timezone.utc).timestamp()
    assert auto_resume_gate.too_old(tmp_path, dead) and not auto_resume_gate.too_old(tmp_path, fresh)
    assert not auto_resume_gate.too_old(tmp_path, "ask-20261225T030000-dddddd")  # no marker: the time in its id
    assert auto_resume_gate.too_old(tmp_path, "warp-nameless")  # no time at all


@pytest.mark.auto_resume_live
def test_admission_books_until_the_free_memory_is_spoken_for(tmp_path, monkeypatch):
    from coordinator_core.testing import suite_admission

    monkeypatch.setattr(suite_admission, "_live_free_ram_mb", lambda: 2.5 * auto_resume_gate.DECLARED_RAM_MB)
    said = [auto_resume_gate.admit(f"ask-20261225T00000{n}-aaaaaa") for n in range(3)]
    assert said[:2] == [None, None] and said[2].startswith("memory: needs")
    assert auto_resume_gate.admit("ask-20261225T000000-aaaaaa") is None  # its own booking never blocks it
    monkeypatch.setattr(suite_admission, "_live_free_ram_mb", lambda: None)
    assert auto_resume_gate.admit("ask-20261225T000009-aaaaaa")


@pytest.mark.auto_resume_live
def test_a_booking_lives_exactly_as_long_as_its_worker(tmp_path, monkeypatch):
    """Seen in a live engine: a start that failed inside the worker kept its memory booked for half an hour."""
    import subprocess
    import sys

    import psutil

    from coordinator_core.testing import suite_admission

    first, second = "ask-20261225T000001-aaaaaa", "ask-20261225T000002-aaaaaa"
    monkeypatch.setattr(suite_admission, "_live_free_ram_mb", lambda: 1.5 * auto_resume_gate.DECLARED_RAM_MB)
    assert auto_resume_gate.admit(first) is None
    worker = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        auto_resume_gate.bind(first, worker.pid, psutil.Process(worker.pid).create_time())
        auto_resume_gate.bind("ask-20261225T000003-aaaaaa", worker.pid, None)  # nothing booked: nothing written
        assert auto_resume_gate.admit(second)
    finally:
        worker.communicate(b"\n")
    assert auto_resume_gate.admit(second) is None


@pytest.mark.parametrize("which", ["pending_oracle", "quota_clear", "stage_wait", "run_token", "abandon_retry"])
def test_every_writer_of_an_automatic_resume_obeys_the_repo_hold(tmp_path, monkeypatch, which):
    """The mint side: nothing is written to the spool under the hold."""
    from coordinator_core.ops.dispatch_emit import pending_oracle, run_token, stage_wait

    root = replay.make_root(tmp_path / "repo", monkeypatch)
    replay.write_marker(root, RUN, "halted")
    hold = root.joinpath(*HOLD)
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.write_text("", encoding="utf-8")
    if which == "pending_oracle":
        event = {"repo": str(root), "delivery_id": "delivery", "clearing_witness": {"kind": "run_ended", "ref": RUN}}
        assert pending_oracle.spool_refire(root, RUN, replay.SIZING, 1, queued=True, recovery_event=event) is False
    elif which == "quota_clear":
        event = {"repo": str(root), "delivery_id": "delivery", "clearing_witness": {"kind": "quota_clear", "ref": "claude"}}
        assert pending_oracle.spool_refire(root, RUN, replay.SIZING, 1, queued=True, recovery_event=event) is False
    elif which == "abandon_retry":
        from coordinator_core.ops import warp_run_deliverable

        assert warp_run_deliverable._spool_retry(root, RUN, replay.SIZING) is False
    elif which == "stage_wait":
        assert not stage_wait._spool_holder_recovery(
            root, RUN, replay.SIZING, 1, source="stage-wait-holder", reason="r", witness={"kind": "run_ended", "ref": RUN},
        )
    else:
        assert run_token._refire_stage_waiter(root, {"run_id": RUN, "sizing_rel": replay.SIZING}) == run_token.REFIRE_HELD
    assert not record.list_pending(str(root)) and not [
        n for n in (os.listdir(record.spool_dir(str(root))) if os.path.isdir(record.spool_dir(str(root))) else []) if n.endswith(".minted")
    ]


def _resume_record(root, run_id, plan="docs/plans/made-up.md"):
    """The hashes a halt keeps of the run's plan and sizing, as they are now."""
    (root / plan).parent.mkdir(parents=True, exist_ok=True)
    (root / plan).write_text("# plan\n", encoding="utf-8")
    prints = halt_resume_record.fingerprint_of(root, plan, replay.SIZING, None)
    (replay._record_dir(root, run_id) / "resume.json").write_text(
        json.dumps({"schema": halt_resume_record.SCHEMA, "resume_plan_rel": plan, "fingerprint": prints}), encoding="utf-8")
    return root / plan


@BUILDS
@pytest.mark.parametrize("change", ["none", "plan edited", "plan gone", "sizing edited"])
def test_a_sizing_or_plan_that_moved_since_the_halt_is_not_started(tmp_path, monkeypatch, build, change):
    fx = build(tmp_path, monkeypatch)
    plan = _resume_record(fx.root, RUN if build is _same_run else PREDECESSOR)
    if change == "plan edited":
        plan.write_text("# plan, another scope\n", encoding="utf-8")
    elif change == "plan gone":
        plan.unlink()
    elif change == "sizing edited":
        (fx.root / replay.SIZING).write_text("deliverable_id: delivery\nsize: L\n", encoding="utf-8")
    for _ in range(3):
        fx.clock += 7200.0
        drain.run(str(fx.root), fire=fx.fire, now=fx.clock)
    if change == "none":
        assert fx.fire.calls == 1
        return
    assert fx.fire.calls == 0 and replay.entry(fx)["recovery_retired"] == auto_resume_gate.MOVED_CAUSE
    assert len([n for n in replay.notices(fx) if n.get("status") == "fire_failed"]) == 1


def test_an_edit_that_is_itself_the_clearance_does_not_bar_the_resume(tmp_path, monkeypatch):
    fx = _same_run(tmp_path, monkeypatch)
    _resume_record(fx.root, RUN).write_text("# plan, gate cleared\n", encoding="utf-8")
    assert auto_resume_gate.moved(fx.root, RUN, {"kind": "run_ended"})
    assert not auto_resume_gate.moved(fx.root, RUN, {"kind": "external_gate_cleared"})
    assert not auto_resume_gate.moved(fx.root, RUN, {"kind": "halt_revised"})


@pytest.mark.parametrize("bar", ["none", "hold", "old", "memory"])
def test_the_sweep_of_minted_runs_that_never_launched_obeys_the_same_gate(tmp_path, monkeypatch, bar):
    """The path the first version of this gate missed: no spool entry owes the run a start, the sweep starts it itself."""
    fx = _new_run(tmp_path, monkeypatch)
    os.unlink(_entry_path(fx))
    drain._clear_owed_fire(str(fx.root), fx.sid)
    if bar == "hold":
        _hold_repo(fx, RUN)
    elif bar == "old":
        monkeypatch.setattr(auto_resume_gate, "too_old", lambda *_: True)
    elif bar == "memory":
        monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: "memory: needs 4096 MB, free 900 MB")
    drain._sweep_minted_never_launched(str(fx.root), time.time() + drain.NEVER_LAUNCHED_SECONDS + 60, fx.fire)
    assert fx.fire.calls == (1 if bar == "none" else 0)


def _pending(tmp_path, monkeypatch):
    """The entry as the engine itself writes it for a halted run, no run minted yet."""
    from coordinator_core.ops.dispatch_emit import pending_oracle

    root = replay.make_root(tmp_path / "repo", monkeypatch)
    replay.write_marker(root, PREDECESSOR, "halted")
    event = {"repo": str(root), "delivery_id": "delivery", "clearing_witness": {"kind": "run_ended", "ref": PREDECESSOR}}
    assert pending_oracle.spool_refire(root, PREDECESSOR, replay.SIZING, 1, queued=True, recovery_event=event)
    (sid,) = record.list_pending(str(root))
    return replay.Fixture(root, sid, _StampingFire(), monkeypatch)


@pytest.mark.parametrize("hold", [_hold_repo, _hold_run], ids=["repo", "run"])
def test_a_waiting_entry_is_not_minted_under_a_hold_and_is_after_it(tmp_path, monkeypatch, hold):
    fx = _pending(tmp_path, monkeypatch)
    asked: list = []

    def evaluate(payload):
        asked.append(payload)
        return {}

    placed = hold(fx, PREDECESSOR)
    for _ in range(3):
        fx.clock += 7200.0
        drain.run(str(fx.root), evaluate=evaluate, fire=fx.fire, now=fx.clock)
    assert asked == [] and record.list_pending(str(fx.root)) == [fx.sid]
    placed.unlink()
    fx.clock += 7200.0
    drain.run(str(fx.root), evaluate=evaluate, fire=fx.fire, now=fx.clock)
    assert len(asked) == 1


@pytest.mark.parametrize("unreadable", [False, True], ids=["hold", "unreadable"])
def test_the_server_drains_nothing_at_its_start_or_on_a_tick_in_a_held_repo(tmp_path, monkeypatch, unreadable):
    from coordinator_core.warm import server

    root = replay.make_root(tmp_path / "repo", monkeypatch)
    drained: list = []
    monkeypatch.setattr(drain, "run", lambda *a, **k: drained.append(a))
    hold = root.joinpath(*HOLD)
    if unreadable:
        hold.mkdir(parents=True)
    else:
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.write_text("", encoding="utf-8")
    server._run_ask_spool_drain(root)
    assert drained == [] and not server._idle_workable(root) and server._idle_work_repos([root]) == []


@pytest.mark.auto_resume_live
def test_the_switch_on_is_written_once_and_never_moved(tmp_path):
    path = (tmp_path / "settings-home").joinpath(*auto_resume_gate.SINCE_PARTS)
    path.unlink()
    first = auto_resume_gate.since()
    kept = path.read_bytes()
    assert abs(first - time.time()) < 5 and set(json.loads(kept)) == {"since"}
    time.sleep(1.1)
    assert auto_resume_gate.since() == first and path.read_bytes() == kept


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("broken", ["garbage", "no moment", "a folder", "not writable"])
def test_without_a_readable_switch_on_nothing_starts(tmp_path, monkeypatch, broken):
    fx = _same_run(tmp_path, monkeypatch)
    path = (tmp_path / "settings-home").joinpath(*auto_resume_gate.SINCE_PARTS)
    if broken == "garbage":
        path.write_text("{", encoding="utf-8")
    elif broken == "no moment":
        path.write_text("{}", encoding="utf-8")
    else:
        path.unlink()
        if broken == "a folder":
            path.mkdir()
        else:
            from coordinator_core import atomic_replace

            def refuse(*_a, **_k):
                raise PermissionError("read-only")

            monkeypatch.setattr(atomic_replace, "atomic_write_bytes", refuse)
    replay.drain_once(fx)
    assert auto_resume_gate.since() is None and fx.fire.calls == 0


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("kind", ["ledger-check", "died_mid_stage"])
def test_a_run_live_at_the_switch_on_that_halts_later_starts(tmp_path, monkeypatch, kind):
    run = "ask-20261223T090000-aaaaaa"
    _switched_on(tmp_path, "2026-12-25T04:00:00Z")
    _run_records(tmp_path, run, halted=kind, halted_at="2026-12-25T06:00:00+00:00")
    stage = {"stage": "staged", "phase": "executing", "last_activity_at": "2026-12-25T05:59:00Z"}
    (replay._record_dir(tmp_path, run) / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    assert not auto_resume_gate.too_old(tmp_path, run)
    _switched_on(tmp_path, "2026-12-25T06:30:00Z")
    assert auto_resume_gate.too_old(tmp_path, run)


@pytest.mark.auto_resume_live
def test_a_revision_after_the_switch_on_is_the_owners_own_call(tmp_path):
    run = "ask-20261201T000000-aaaaaa"
    _run_records(tmp_path, run, halted="room", halted_at="2026-12-01T01:00:00+00:00")
    revised = lambda at: {"kind": "halt_revised", "ref": run, "revision": at}  # noqa: E731
    assert auto_resume_gate.too_old(tmp_path, run, revised("2026-12-19T15:13:59Z"))
    assert not auto_resume_gate.too_old(tmp_path, run, revised("2026-12-25T15:13:59Z"))


def _sibling(root, *, stage: str, resumed_from=None) -> str:
    """Another made-up run of the same sizing, as the tick's scan recorded it."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    other = "ask-20261225T000100-eeeeee"
    replay.write_stage(root, other, stage)
    (replay._record_dir(root, other) / "run.json").write_text(json.dumps({"resumed_from": resumed_from}), encoding="utf-8")
    runs = {run: {"sz": replay.SIZING, "st": "halted", "hs": "halted"} for run in (RUN, PREDECESSOR)}
    runs[other] = {"sz": replay.SIZING, "st": stage}
    path = root / unlanded_ask.STATE_DIR / unlanded_ask._RUNS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runs": runs}), encoding="utf-8")
    unlanded_ask.reset()
    return other


@BUILDS
@pytest.mark.parametrize("state,starts", [("landed", 0), ("live", 0), ("halted", 1)])
def test_a_sizing_another_run_landed_or_works_on_is_not_started(tmp_path, monkeypatch, build, state, starts):
    from coordinator_core.warm import live_runs

    fx = build(tmp_path, monkeypatch)
    other = _sibling(fx.root, stage="staged" if state == "live" else state)
    monkeypatch.setattr(live_runs, "run_stage_live", lambda root, run_id, *_a, **_k: state == "live" and run_id == other)
    for _ in range(3):
        fx.clock += 7200.0
        drain.run(str(fx.root), fire=fx.fire, now=fx.clock)
    assert fx.fire.calls == starts
    if not starts:
        assert replay.entry(fx)["recovery_retired"] == auto_resume_gate.OVERTAKEN_CAUSE
        assert len([n for n in replay.notices(fx) if n.get("status") == "fire_failed"]) == 1


def test_the_writer_of_a_resume_asks_for_a_sibling_too(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import pending_oracle

    root = replay.make_root(tmp_path / "repo", monkeypatch)
    replay.write_marker(root, PREDECESSOR, "halted")
    event = {"repo": str(root), "delivery_id": "delivery", "clearing_witness": {"kind": "run_ended", "ref": PREDECESSOR}}
    ask = lambda: pending_oracle.spool_refire(root, PREDECESSOR, replay.SIZING, 1, queued=True, recovery_event=event)  # noqa: E731
    _sibling(root, stage="landed")
    assert not ask() and record.list_pending(str(root)) == []
    _sibling(root, stage="landed", resumed_from=PREDECESSOR)  # its own resume is no other run
    assert ask()


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("outcome,booked", [("fails", 0), ("starts", 1)])
def test_a_start_that_failed_gives_its_memory_back(tmp_path, monkeypatch, outcome, booked):
    from coordinator_core.group_em import capacity_admit
    from coordinator_core.testing import suite_admission

    monkeypatch.setattr(suite_admission, "_live_free_ram_mb", lambda: 64000.0)
    fx = _same_run(tmp_path, monkeypatch)
    if outcome == "fails":
        from coordinator_core.ops.workflow_fire.fire import ChildSpawnFailedError

        def fire(*_a, **_k):
            raise ChildSpawnFailedError("no child")

        fx.fire = fire
    replay.drain_once(fx)
    rows = [row for row in capacity_admit._rows(capacity_admit.grants_path()) if str(row.get("run")).endswith(RUN)]
    assert len(rows) == booked


@pytest.mark.parametrize("launcher_of,stage,starts", [(RUN, "minted", 1), (RUN, "staged", 0), (PREDECESSOR, "minted", 0)])
def test_the_run_its_own_launcher_minted_never_blocks_a_restart(tmp_path, monkeypatch, launcher_of, stage, starts):
    """Seen in a live engine on 25 December: a run halted before it had a resume record starts over, and waited for itself."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    fx = _same_run(tmp_path, monkeypatch)
    other = _sibling(fx.root, stage=stage)
    monkeypatch.setattr(drain, "_stuck_at_minted", lambda root, run_id: False)
    run_token.mint(fx.root, other, f"{RUN_DIR_ROOT}/{other}.workflow.mjs", session_id=None, sizing_rel=replay.SIZING)
    spill = fx.root / RUN_DIR_ROOT / "defer-params-0123456789ab.json"
    spill.write_text(json.dumps({"preminted_run_id": other, "launcher_id": f"resume-{launcher_of}-c082c8"}), encoding="utf-8")
    replay.drain_once(fx)
    assert fx.fire.calls == starts


def _waiter(root, run_id: str, stage: str) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait

    replay.write_stage(root, run_id, stage)
    assert stage_wait.park(root, run_id, ["ask-20261223T000000-ffffff"], [], session_id="made-up", sizing_rel=replay.SIZING)


def _halted_once(root, run_id: str, status: str) -> None:
    _run_records(root, run_id, halted="ledger-check", halted_at="2026-12-24T11:00:00+00:00")
    marker = replay._record_dir(root, run_id) / "halted.json"
    marker.write_text(json.dumps({**json.loads(marker.read_text(encoding="utf-8")), "status": status}), encoding="utf-8")


WAITERS = pytest.mark.parametrize(
    "stamp,halted,starts",
    [("20261224T100000", "", 1), ("20261223T100000", "", 0), ("20261224T100000", "halted", 0), ("20261224T100000", "resumed", 1)],
    ids=["yesterday", "before the list", "halted", "resumed, then waited"],
)


@pytest.mark.auto_resume_live
@WAITERS
def test_a_run_that_waited_at_the_switch_on_is_spooled_when_its_blocker_ends(tmp_path, monkeypatch, stamp, halted, starts):
    from coordinator_core.ops.dispatch_emit import run_token

    _switched_on(tmp_path, "2026-12-25T05:00:00Z")
    root, run = replay.make_root(tmp_path / "repo", monkeypatch), f"ask-{stamp}-aaaaaa"
    _waiter(root, run, "staged")
    if halted:
        _halted_once(root, run, halted)
    said = run_token._refire_stage_waiter(root, {"run_id": run, "sizing_rel": replay.SIZING, "started_at": 1})
    assert said == (run_token.REFIRE_SPOOLED if starts else auto_resume_gate.OLD_CAUSE)
    assert len(record.list_pending(str(root))) == starts


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("stamp,told", [("20261224T100000", 1), ("20261223T100000", 0)])
def test_a_waiter_that_is_not_started_is_not_announced_as_started(tmp_path, monkeypatch, stamp, told):
    from coordinator_core.ops.dispatch_emit import stage_wait

    _switched_on(tmp_path, "2026-12-25T05:00:00Z")
    root, run, said = replay.make_root(tmp_path / "repo", monkeypatch), f"ask-{stamp}-aaaaaa", []
    monkeypatch.setattr(stage_wait, "_notify_started", lambda root, rec: said.append(rec["run_id"]))
    _waiter(root, run, "staged")
    stage_wait.sweep_terminal(root)  # its blocker left no record: ended
    assert stage_wait.read(root, run)["started"] and said == [run] * told


@pytest.mark.auto_resume_live
@WAITERS
def test_a_run_that_waited_at_the_switch_on_is_launched_once(tmp_path, monkeypatch, stamp, halted, starts):
    monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: None)
    _switched_on(tmp_path, "2026-12-25T05:00:00Z")
    limit = datetime(2026, 11, 29 if stamp > "20261224" else 30, tzinfo=timezone.utc)  # the day of RUN, or the one after
    monkeypatch.setattr(auto_resume_gate, "LISTED_SINCE", limit.timestamp())
    root = replay.make_root(tmp_path / "repo", monkeypatch)
    fx = replay.mint_entry(root, monkeypatch)
    header, payload = record.read_entry(_entry_path(fx))
    header.pop("recovery_event")
    body = {**json.loads(payload), "tool_use_id": f"stage-wait-{RUN}-1"}
    script = root / RUN_DIR_ROOT / f"{RUN}.workflow.mjs"
    script.write_bytes(b"// the waiter's own script")
    sealed = hashlib.sha256(script.read_bytes()).hexdigest()
    header.update(minted_at=time.time(), script_path=str(script), sha256=sealed)
    drain._rewrite(_entry_path(fx), header, json.dumps(body).encode("utf-8"))
    if halted:
        _halted_once(root, RUN, halted)
    else:
        (replay._record_dir(root, RUN) / "halted.json").unlink(missing_ok=True)
    _waiter(root, RUN, "minted")
    fx.fire = _StampingFire()
    for _ in range(3):
        fx.clock += 5.0
        drain.run(str(root), fire=fx.fire, now=fx.clock)
    assert fx.fire.calls == starts
    if not starts:
        assert replay.entry(fx)["recovery_retired"] == auto_resume_gate.OLD_CAUSE


@pytest.mark.parametrize("incomplete, bar", [([], "landed-then-marked-failed"), (["C2"], None)])
def test_a_run_whose_fire_landed_everything_is_never_started_again(tmp_path, monkeypatch, incomplete, bar):
    """Its marker says halted all the same; a partial landing still resumes for its open rows."""
    from coordinator_core.ops.dispatch_emit import staged_stall

    run = "ask-20261225T070000-abcdef"
    fire = {"run_id": run, "outcome": "failed", "error": "RuntimeError: engine criterion is indeterminate",
            "landing": {"committed": True, "sha": "a" * 40, "criterion_status": "indeterminate"},
            "result": {"schema": "wake-digest", "completed": True, "incomplete": incomplete}}
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [(tmp_path / "f.json", fire)])
    assert auto_resume_gate.barred(tmp_path, run) == bar
    assert auto_resume_gate.barred(tmp_path, "ask-20261225T070000-fedcba") is None


def _engine_made_run(root, run_id, resumed_from, *, stage=None, engine=True, halted_at="2026-12-25T06:21:28+00:00"):
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    _run_records(root, run_id, halted="minted_without_dispatch", halted_at=halted_at, resumed_from=resumed_from)
    (replay._record_dir(root, run_id) / "run-stage.json").write_text(json.dumps({"stage": "halted", "phase": "review", **stage}), encoding="utf-8")
    submission = root / RUN_DIR_ROOT / run_id / "submission.json"
    submission.parent.mkdir(parents=True, exist_ok=True)
    call = json.dumps([str(root), "dlv", "predecessor", resumed_from]) if engine else "toolu_1"
    submission.write_text(json.dumps({"run_id": run_id, "session_id": "sess-1", "tool_use_id": call}), encoding="utf-8")


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("engine", [True, False])
def test_a_run_the_engine_made_before_the_switch_is_as_old_as_the_request_it_continues(tmp_path, monkeypatch, engine):
    """Seen on 25 December: requests of 19 December, resumed at 05:29Z by the version before, one of which failed at 06:43Z.
    The owner's own resume that fails after the switch is new work."""
    switch = datetime(2026, 12, 25, 6, 36, 42, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(auto_resume_gate, "since", lambda: switch)
    old, made = "ask-20261219T144709-b00aa9", "warp-made-up-20261225T052925-52c606"
    _run_records(tmp_path, old, halted="room", halted_at="2026-12-19T14:50:00+00:00")
    _engine_made_run(tmp_path, made, old, stage={"last_activity_at": "2026-12-25T06:43:01Z"}, engine=engine)
    assert auto_resume_gate.stopped_at(tmp_path, made) > switch
    assert auto_resume_gate.too_old(tmp_path, made) is engine


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("asked, made, old", [("20261216T100000", "20261225T023100", True), ("20261225T070000", "20261225T080000", False)])
def test_an_executing_run_the_sweep_halts_after_the_switch_keeps_the_age_of_its_chain(tmp_path, monkeypatch, asked, made, old):
    """Seen on the Mac: made at 02:31Z for a request of 16 December, still marked executing. What this engine resumes stays free."""
    switch = datetime(2026, 12, 25, 6, 36, 42, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(auto_resume_gate, "since", lambda: switch)
    first, middle, last = f"ask-{asked}-aaaaaa", f"warp-m-{asked}-bbbbbb", f"warp-m-{made}-cccccc"
    _run_records(tmp_path, first, halted="ledger-check", halted_at=f"2026-12-{asked[6:8]}T{asked[9:11]}:30:00+00:00")
    _run_records(tmp_path, middle, halted="ledger-check", halted_at=f"2026-12-{asked[6:8]}T{asked[9:11]}:40:00+00:00", resumed_from=first)
    _engine_made_run(tmp_path, last, middle, stage={"phase": "executing", "last_activity_at": "2026-12-25T08:30:00Z"},
                     halted_at="2026-12-25T09:00:00+00:00")
    assert auto_resume_gate.too_old(tmp_path, last) is old


@pytest.mark.auto_resume_live
def test_the_sweeps_own_stamp_is_not_the_last_sign_of_the_run(tmp_path, monkeypatch):
    """Seen on 25 December: a run last started at 03:33Z, halted by the sweep at 06:37:17Z, which stamped its stage too."""
    switch = datetime(2026, 12, 25, 6, 36, 42, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(auto_resume_gate, "since", lambda: switch)
    run = "warp-made-up-20261225T031600-0b2541"
    _engine_made_run(tmp_path, run, "ask-20261225T025551-10f22a", engine=False, halted_at="2026-12-25T06:37:17.181794+00:00",
                     stage={"last_activity_at": "2026-12-25T06:37:17Z", "wall_started_at": "2026-12-25T03:33:00Z", "started_at": "2026-12-25T03:16:02Z"})
    assert auto_resume_gate.stopped_at(tmp_path, run) == datetime(2026, 12, 25, 3, 33, tzinfo=timezone.utc).timestamp()
    assert auto_resume_gate.too_old(tmp_path, run)
