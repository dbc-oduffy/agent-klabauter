"""stage_wait: park, wake_on_end, expired against real run-token records and the real notice file."""

from __future__ import annotations

import json
import subprocess
import time

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ask_spool import notice
from coordinator_core.ops.dispatch_emit import run_token, stage_wait
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    return root


def _notices(root, session):
    return notice.consume_notices(str(root), session)


def test_halted_holder_requires_all_typed_blockers_to_clear(repo, monkeypatch):
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import blocker_check, halt_pauses, pending_oracle, stranded_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    holder, predecessor = "holder", "predecessor"
    sizing = "state/sizings/holder.yaml"
    delivery = "dlv-holder"
    (repo / sizing).parent.mkdir(parents=True)
    (repo / sizing).write_text(f"deliverable_id: {delivery}\n", encoding="utf-8")
    marker = record_dir(repo, holder) / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"status": "halted", "halted": "parked", "sizing_rel": sizing}), encoding="utf-8")
    pause = halt_pauses.Pause(holder, "parked", sizing, "", "2026-12-03T00:00:00Z")
    monkeypatch.setattr(halt_pauses, "open_pauses", lambda root: [pause])
    real_end = blocker_check._run_end
    monkeypatch.setattr(blocker_check, "_run_end", lambda root, owner, *a, **k: (
        blocker_check.Verdict(blocker_check.LIVE, {"sizing_rel": sizing}) if owner == holder
        else real_end(root, owner, *a, **k)))
    stage_wait.park(repo, "waiter", [holder], [])
    run_token._stamp_resume(repo, "waiter", {"holder_refires": {holder: 4}})
    stage_wait.park(repo, holder, [
        {"kind": "run_landed", "ref": predecessor},
        {"kind": "file_state", "ref": "ready"},
    ], [])
    calls = []
    real_spool = pending_oracle.spool_refire

    def publish(root, run_id, sizing_rel, attempt, **kwargs):
        calls.append(kwargs["recovery_event"])
        return real_spool(root, run_id, sizing_rel, attempt, **kwargs)

    monkeypatch.setattr(pending_oracle, "spool_refire", publish)
    assert stage_wait.resume_halted_holders(repo) == []
    landed = record_dir(repo, predecessor) / "halted.json"
    landed.parent.mkdir(parents=True)
    sha = "b" * 40
    landed.write_text(json.dumps({"status": "landed", "sha": sha}), encoding="utf-8")
    assert stage_wait.resume_halted_holders(repo) == []
    assert calls == []

    (repo / "ready").touch()
    assert [(a["action"], a["attempt"]) for a in stage_wait.resume_halted_holders(repo)] == [("holder-resume", 5)]
    path = stage_wait._path(repo, "waiter")
    assert stranded_wait._owner_refire(repo, path, holder, sizing, "parked") is None
    assert stage_wait.resume_halted_holders(repo) == []
    first, other_caller, repeated = calls
    assert other_caller == repeated == first
    assert calls[0] == {
        "repo": str(repo.resolve()), "delivery_id": delivery,
        "clearing_witness": {"kind": "stage_wait_cleared", "ref": holder, "blockers": [
            {"blocker": {"kind": "file_state", "ref": "ready"}},
            {"blocker": {"kind": "run_landed", "ref": predecessor}, "sha": sha},
        ]},
    }
    (entry,) = spool.list_pending(str(repo))
    header, _ = spool.read_entry(spool.entry_path(str(repo), entry))
    assert header["queued"] and header["recovery_event"] == calls[0]
    assert stage_wait.sweep_terminal(repo) == []
    assert spool.list_pending(str(repo)) == [entry]
    (repo / "ready").unlink()
    assert pending_oracle.recovery_identity(repo, holder, sizing, header["recovery_event"]) is None


@pytest.mark.parametrize("halted, cleared_wait", [("criterion_not_met", True), ("parked", False)])
def test_a_dead_holder_without_positive_clearance_is_not_resumed(repo, monkeypatch, halted, cleared_wait):
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import halt_pauses
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    sizing = "state/sizings/holder.yaml"
    (repo / sizing).parent.mkdir(parents=True)
    (repo / sizing).write_text("deliverable_id: dlv-holder\n", encoding="utf-8")
    marker = record_dir(repo, "holder") / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"status": "halted", "halted": halted, "sizing_rel": sizing}), encoding="utf-8")
    pause = halt_pauses.Pause("holder", halted, sizing, "", "2026-12-03T00:00:00Z")
    monkeypatch.setattr(halt_pauses, "open_pauses", lambda root: [pause])
    stage_wait.park(repo, "waiter", ["holder"], [])
    if cleared_wait:
        stage_wait.park(repo, "holder", [{"kind": "file_state", "ref": "ready"}], [])
        (repo / "ready").touch()

    assert stage_wait.resume_halted_holders(repo) == []
    assert spool.list_pending(str(repo)) == []


def test_halted_holder_can_recover_with_only_a_file_blocker(repo):
    from coordinator_core.ops.dispatch_emit import pending_oracle

    sizing = "sizing.yaml"
    (repo / sizing).write_text("deliverable_id: dlv-holder\n", encoding="utf-8")
    stage_wait.park(repo, "holder", [{"kind": "file_state", "ref": "ready"}], [])
    assert stage_wait._holder_witness(repo, "holder", "parked") is None
    (repo / "ready").touch()
    witness = stage_wait._holder_witness(repo, "holder", "parked")
    assert witness == {"kind": "stage_wait_cleared", "ref": "holder", "blockers": [
        {"blocker": {"kind": "file_state", "ref": "ready"}},
    ]}
    event = {"repo": str(repo.resolve()), "delivery_id": "dlv-holder", "clearing_witness": witness}
    assert pending_oracle.spool_refire(repo, "holder", sizing, 5, recovery_event=event)


def test_single_landed_dependency_is_submitted_as_a_landing_receipt(repo):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    stage_wait.park(repo, "holder", [{"kind": "run_landed", "ref": "predecessor"}], [])
    assert stage_wait._holder_witness(repo, "holder", "parked") is None
    marker = record_dir(repo, "predecessor") / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"status": "landed", "sha": "b" * 40}), encoding="utf-8")

    assert stage_wait._holder_witness(repo, "holder", "parked") == {
        "kind": "run_landed", "ref": "predecessor", "sha": "b" * 40,
    }


def test_park_writes_one_record_with_deadline(repo) -> None:
    rec = stage_wait.park(repo, "waiter", ["b1", "b2"], ["a.py"], session_id="s1", now=1000.0)
    assert rec["blockers"] == ["b1", "b2"]
    assert rec["deadline"] == 1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S
    assert stage_wait.read(repo, "waiter") == rec
    home = run_token._record_home(repo)
    assert [p.name for p in (home / "coordinator-warp-stage-waits").iterdir()] == ["waiter.json"]


def test_park_stores_sizing_and_reason_only_when_given(repo) -> None:
    plain = stage_wait.park(repo, "w1", ["b1"], [])
    tagged = stage_wait.park(repo, "w2", ["b1"], [], sizing_rel="docs/x.yaml", reason="co-tenant-wait")
    assert "sizing_rel" not in plain and "reason" not in plain
    assert stage_wait.read(repo, "w2")["sizing_rel"] == "docs/x.yaml"
    assert tagged["reason"] == "co-tenant-wait"


def test_repeat_park_keeps_first_deadline(repo) -> None:
    stage_wait.park(repo, "waiter", ["b1"], [], now=1000.0)
    again = stage_wait.park(repo, "waiter", ["b1", "b2"], [], now=5000.0)
    assert again["deadline"] == 1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S
    assert again["blockers"] == ["b1", "b2"]


def test_wake_on_last_blocker_notifies_once_and_returns_waiter_once(repo) -> None:
    stage_wait.park(repo, "waiter", ["b1", "b2"], ["a.py"], session_id="s1")
    assert stage_wait.wake_on_end(repo, "b1") == []
    assert _notices(repo, "s1") == []
    woken = stage_wait.wake_on_end(repo, "b2")
    assert [w["run_id"] for w in woken] == ["waiter"]
    notes = _notices(repo, "s1")
    assert [(n["status"], n["run_id"]) for n in notes] == [("started", "waiter")]
    assert stage_wait.read(repo, "waiter")["started"] is True
    assert stage_wait.wake_on_end(repo, "b2") == []
    assert stage_wait.wake_on_end(repo, "b1") == []
    assert _notices(repo, "s1") == []


def test_end_event_wakes_only_waiters_naming_it(repo) -> None:
    stage_wait.park(repo, "w1", ["b1"], [], session_id="s1")
    stage_wait.park(repo, "w2", ["b9"], [], session_id="s2")
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "b1")] == ["w1"]
    assert stage_wait.read(repo, "w2")["started"] is False


def test_park_keeps_a_commit_landed_blocker_and_a_wake_never_clears_it(repo) -> None:
    blocker = {"kind": "commit_landed", "ref": "docs/a.md", "base": "a" * 40}
    rec = stage_wait.park(repo, "w1", [blocker, "b1"], [])
    assert {"kind": "commit_landed", "ref": "docs/a.md", "base": "a" * 40} in rec["typed_blockers"]
    assert stage_wait.wake_on_end(repo, "b1") == []
    assert stage_wait.wake_on_end(repo, "docs/a.md") == []
    assert [b["kind"] for b in stage_wait.read(repo, "w1")["typed_blockers"]] == ["commit_landed"]


def test_expired_reports_deadline(repo) -> None:
    assert stage_wait.expired(repo, "nobody") is False
    stage_wait.park(repo, "waiter", ["b1"], [], now=1000.0)
    assert stage_wait.expired(repo, "waiter", now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S - 1) is False
    assert stage_wait.expired(repo, "waiter", now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S) is True


def test_started_waiter_is_never_expired(repo) -> None:
    stage_wait.park(repo, "waiter", ["b1"], [], now=1000.0)
    stage_wait.wake_on_end(repo, "b1")
    assert stage_wait.expired(repo, "waiter", now=1e12) is False


def test_park_refuses_empty_blockers_and_bad_run_id(repo) -> None:
    with pytest.raises(ValueError):
        stage_wait.park(repo, "waiter", [], [])
    assert stage_wait.park(repo, "../escape", ["b1"], []) is None


def test_clear_removes_record_and_marker(repo) -> None:
    stage_wait.park(repo, "waiter", ["b1"], [])
    stage_wait.wake_on_end(repo, "b1")
    stage_wait.clear(repo, "waiter")
    assert stage_wait.read(repo, "waiter") is None
    stage_wait.park(repo, "waiter", ["b2"], [], session_id="s1")
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "b2")] == ["waiter"]


def test_stage_hold_prompt_runs_the_op_once_with_no_shell_clock_or_sleep() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    js = ask_compose._stage_recover_js(head="H", anchor="A", repo_root="/r", run_id="r1")
    assert "date -u +%s" not in js
    assert "until [" not in js and "do sleep 2; done" not in js and "run `sleep 60`" not in js
    assert "Never wait, sleep, loop or read a clock" in js
    assert "never re-run the op" in js
    assert "Return its reply verbatim as stage_reply" in js


def test_wake_without_record_home_is_empty(tmp_path: Path) -> None:
    assert stage_wait.wake_on_end(tmp_path / "no-git", "b1") == []


def test_park_and_wake_spawn_nothing_and_stay_under_budget(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(AssertionError("spawn")))
    start = time.process_time()
    stage_wait.park(repo, "waiter", ["b1"], ["a.py"], session_id="s1")
    stage_wait.wake_on_end(repo, "b1")
    assert time.process_time() - start < 0.2
    assert spawned == []


class _NoThreadLock:
    """Stands in for per-process `_lock`: separate engine processes share only the record lock file."""

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def test_concurrent_blocker_ends_in_separate_processes_still_wake_the_waiter(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    monkeypatch.setattr(stage_wait, "_lock", _NoThreadLock())
    real_write = stage_wait._write

    def slow_write(path, record) -> None:
        time.sleep(0.01)
        real_write(path, record)

    monkeypatch.setattr(stage_wait, "_write", slow_write)
    for i in range(10):
        waiter = f"w{i}"
        stage_wait.park(repo, waiter, ["b1", "b2"], [], session_id="s1")
        out = []
        barrier = threading.Barrier(2)

        def end(blocker) -> None:
            barrier.wait()
            out.extend(stage_wait.wake_on_end(repo, blocker))

        threads = [threading.Thread(target=end, args=(b,)) for b in ("b1", "b2")]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert [w["run_id"] for w in out] == [waiter]
        assert stage_wait.read(repo, waiter)["started"] is True


def test_typed_blockers_and_record_level_actions_round_trip(repo) -> None:
    rec = stage_wait.park(
        repo, "waiter", [{"kind": "file_state", "ref": "a/b.txt", "want": "exists"}, "b1"], [],
        resume_action="notify", on_blocker_dead="proceed",
    )
    assert [(b["kind"], b["ref"]) for b in rec["typed_blockers"]] == [("file_state", "a/b.txt"), ("run_end", "b1")]
    assert rec["typed_blockers"][0]["want"] == "exists"
    assert rec["blockers"] == ["a/b.txt", "b1"]
    assert (rec["resume_action"], rec["on_blocker_dead"]) == ("notify", "proceed")
    again = stage_wait.park(repo, "waiter", ["b1"], [])
    assert (again["resume_action"], again["on_blocker_dead"]) == ("notify", "proceed")
    plain = stage_wait.park(repo, "w2", ["b1"], [])
    assert (plain["resume_action"], plain["on_blocker_dead"]) == ("refire", "proceed")
    retired = stage_wait.park(repo, "w3", ["b1"], [], on_blocker_dead="surface")
    assert retired["on_blocker_dead"] == "proceed" and stage_wait.read(repo, "w3")["on_blocker_dead"] == "proceed"


def test_park_refuses_unknown_kind_and_action(repo) -> None:
    with pytest.raises(ValueError):
        stage_wait.park(repo, "waiter", [{"kind": "bogus", "ref": "x"}], [])
    with pytest.raises(ValueError):
        stage_wait.park(repo, "waiter", ["b1"], [], resume_action="bogus")
    with pytest.raises(ValueError):
        stage_wait.park(repo, "waiter", ["b1"], [], on_blocker_dead="bogus")
    assert stage_wait.read(repo, "waiter") is None


def test_legacy_string_record_reads_as_run_end_blockers(repo) -> None:
    import json

    stage_wait.park(repo, "waiter", ["b1"], [], session_id="s1")
    path = stage_wait._path(repo, "waiter")
    legacy = json.loads(path.read_text(encoding="utf-8"))
    for key in ("typed_blockers", "resume_action", "on_blocker_dead"):
        legacy.pop(key)
    legacy["blockers"] = ["b1", "b2"]
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert stage_wait.read(repo, "waiter")["typed_blockers"] == [
        {"kind": "run_end", "ref": "b1"}, {"kind": "run_end", "ref": "b2"},
    ]
    assert stage_wait.wake_on_end(repo, "b1") == []
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "b2")] == ["waiter"]


def test_end_event_matches_ref_and_ignores_non_run_kinds(repo) -> None:
    stage_wait.park(repo, "waiter", [{"kind": "file_state", "ref": "b1"}, "b2"], [], session_id="s1")
    assert stage_wait.wake_on_end(repo, "b1") == []
    assert stage_wait.wake_on_end(repo, "b2") == []
    rec = stage_wait.read(repo, "waiter")
    assert rec["started"] is False
    assert [b["kind"] for b in rec["typed_blockers"]] == ["file_state"]


def test_run_landed_blocker_is_not_cleared_by_end_alone(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    stage_wait.park(repo, "waiter", [{"kind": "run_landed", "ref": "b1"}], [], session_id="s1", resume_action="close_landed")
    monkeypatch.setattr(stage_wait, "_landed_cleared", lambda root, ref: False)
    assert stage_wait.wake_on_end(repo, "b1") == []
    rec = stage_wait.read(repo, "waiter")
    assert rec["started"] is False and rec["blockers"] == ["b1"]
    assert _notices(repo, "s1") == []
    monkeypatch.setattr(stage_wait, "_landed_cleared", lambda root, ref: True)
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "b1")] == ["waiter"]
    assert stage_wait.read(repo, "waiter")["started"] is True


def test_run_landed_without_evaluator_stays_parked(repo) -> None:
    stage_wait.park(repo, "waiter", [{"kind": "run_landed", "ref": "b1"}], [])
    assert stage_wait._landed_cleared(repo, "b1") is False
    assert stage_wait.wake_on_end(repo, "b1") == []


def test_kind_and_action_constants_are_exported() -> None:
    assert stage_wait.BLOCKER_KINDS == (
        "run_end", "run_landed", "file_state", "oracle_check", "remote_run", "commit_landed",
    )
    assert stage_wait.RESUME_ACTIONS == ("refire", "close_landed", "notify")
    assert stage_wait.ON_BLOCKER_DEAD == ("surface", "proceed")
    assert stage_wait.DEAD_POLICY == "proceed"


def test_a_stored_surface_policy_reads_as_proceed(repo) -> None:
    import json

    stage_wait.park(repo, "waiter", ["b1"], [])
    path = stage_wait._path(repo, "waiter")
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["on_blocker_dead"] = "surface"
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert stage_wait.read(repo, "waiter")["on_blocker_dead"] == "proceed"


def _spool_spy(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ask_spool import record as spool

    spooled: list = []
    monkeypatch.setattr(spool, "spool_ask", lambda *a, **k: spooled.append(k.get("reason")))
    return spooled


def test_sweep_terminal_starts_waiter_whose_blocker_already_cleared(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    stage_wait.park(repo, "waiter", ["gone", "alive"], [], session_id="s1")
    monkeypatch.setattr(
        blocker_check, "evaluate",
        lambda root, b: blocker_check.Verdict(blocker_check.CLEARED if b["ref"] == "gone" else blocker_check.LIVE, {}),
    )
    assert stage_wait.sweep_terminal(repo) == []
    assert stage_wait.read(repo, "waiter")["blockers"] == ["alive"]
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, b: blocker_check.Verdict(blocker_check.CLEARED, {}))
    assert [w["run_id"] for w in stage_wait.sweep_terminal(repo)] == ["waiter"]
    assert [(n["status"], n["run_id"]) for n in _notices(repo, "s1")] == [("started", "waiter")]
    assert stage_wait.sweep_terminal(repo) == []


def test_sweep_terminal_leaves_live_dead_and_pending_blockers_parked(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    stage_wait.park(repo, "waiter", ["b1"], [])
    for state in (blocker_check.LIVE, blocker_check.DEAD, blocker_check.PENDING):
        monkeypatch.setattr(blocker_check, "evaluate", lambda root, b, s=state: blocker_check.Verdict(s, {}))
        assert stage_wait.sweep_terminal(repo) == []
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, b: (_ for _ in ()).throw(RuntimeError("boom")))
    assert stage_wait.sweep_terminal(repo) == []
    assert stage_wait.read(repo, "waiter")["started"] is False


def test_run_token_sweep_resumes_cleared_waiter_by_spooling_only(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    spooled = _spool_spy(monkeypatch)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawn")))
    stage_wait.park(repo, "waiter", ["gone"], [], session_id="s1", sizing_rel="state/sizings/x.yaml")
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, b: blocker_check.Verdict(blocker_check.LIVE, {}))
    assert run_token.sweep_terminal_waiters(repo) == []
    assert spooled == []
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, b: blocker_check.Verdict(blocker_check.CLEARED, {}))
    assert [w["run_id"] for w in run_token.sweep_terminal_waiters(repo)] == ["waiter"]
    assert spooled == ["stage-wait: blocker ended"]
    assert stage_wait.read(repo, "waiter")["woken_at"]


def test_halt_landing_wakes_waiters_parked_behind_the_halted_run(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _spool_spy(monkeypatch)
    script = "scratch/warp/x.mjs"
    token = run_token.mint(repo, "halter", script)
    stage_wait.park(repo, "waiter", ["halter"], [], session_id="s1")
    run_token.note_halt_landing(repo, "halter", "wrong-token", script, {"sha": "a" * 40})
    assert stage_wait.read(repo, "waiter")["started"] is False
    run_token.note_halt_landing(repo, "halter", token, script, {"sha": "a" * 40})
    assert stage_wait.read(repo, "waiter")["started"] is True
    assert [(n["status"], n["run_id"]) for n in _notices(repo, "s1")] == [("started", "waiter")]


def test_stale_record_lock_is_stolen_and_fresh_one_is_not_left_behind(repo) -> None:
    import os

    stage_wait.park(repo, "waiter", ["b1"], [], session_id="s1")
    lock = stage_wait._path(repo, "waiter").with_suffix(stage_wait._LOCK_SUFFIX)
    lock.write_text("")
    old = time.time() - stage_wait._LOCK_STALE_S - 5
    os.utime(lock, (old, old))
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "b1")] == ["waiter"]
    assert not lock.exists()


def _halt_marker(repo: Path, run_id: str, sizing: str, status: str = "halted") -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    marker = record_dir(repo, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": status, "halted": "parked", "sizing_rel": sizing}), encoding="utf-8")


_SIZING = "state/sizings/waiter.yaml"


def _waiter_repo(repo: Path, blockers=("b1",), waiter_marker: str = "") -> None:
    (repo / _SIZING).parent.mkdir(parents=True, exist_ok=True)
    (repo / _SIZING).write_text("deliverable_id: dlv-waiter\n", encoding="utf-8")
    if waiter_marker:
        _halt_marker(repo, "waiter", _SIZING, waiter_marker)
    stage_wait.park(repo, "waiter", list(blockers), [], session_id="s1", sizing_rel=_SIZING)


def _started_marker(repo: Path) -> Path:
    return stage_wait._path(repo, "waiter").with_suffix(stage_wait._STARTED_SUFFIX)


def test_two_halted_blockers_leave_the_waiter_unspooled_and_unstarted(repo) -> None:
    from coordinator_core.ask_spool import record as spool

    _waiter_repo(repo, ("b1", "b2"), waiter_marker="halted")
    for blocker in ("b1", "b2"):
        _halt_marker(repo, blocker, _SIZING)
    run_token._wake_stage_waiters(repo, "b1")
    run_token._wake_stage_waiters(repo, "b2")
    record = stage_wait.read(repo, "waiter")
    spooled = spool.list_pending(str(repo))
    assert spooled == []
    assert record["started"] is False and not _started_marker(repo).exists()
    assert record["blockers"] == ["b2"]
    assert "resumed_by" not in record


def test_wake_then_resume_spools_the_refire_and_stamps_it(repo) -> None:
    from coordinator_core.ask_spool import record as spool

    _waiter_repo(repo)
    run_token._wake_stage_waiters(repo, "b1")
    (entry,) = spool.list_pending(str(repo))
    record = stage_wait.read(repo, "waiter")
    assert entry
    assert record["started"] is True and "resumed_by" not in record and record["action"] == "refire"


def test_obstructed_spool_reopens_the_claim_and_a_sweep_retries_without_a_second_notice(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool import record as spool

    _waiter_repo(repo)
    real = spool.spool_ask

    def refuse(*a, **k):
        raise OSError("spool unwritable")

    monkeypatch.setattr(spool, "spool_ask", refuse)
    run_token._wake_stage_waiters(repo, "b1")
    record = stage_wait.read(repo, "waiter")
    assert record["started"] is False and "resumed_by" not in record
    assert not _started_marker(repo).exists()
    assert [(n["status"], n["run_id"]) for n in _notices(repo, "s1")] == [("started", "waiter")]
    monkeypatch.setattr(spool, "spool_ask", real)
    assert [w["run_id"] for w in run_token.sweep_terminal_waiters(repo)] == ["waiter"]
    assert len(spool.list_pending(str(repo))) == 1
    assert stage_wait.read(repo, "waiter")["woken_at"]
    assert _notices(repo, "s1") == []
    assert run_token.sweep_terminal_waiters(repo) == []


def test_a_lost_start_claim_after_admission_returns_nothing_and_leaves_the_record_unstarted(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _waiter_repo(repo)
    path = stage_wait._path(repo, "waiter")
    record = stage_wait.read(repo, "waiter")
    admitted: list = []

    def admit(root, rec):
        admitted.append(rec["run_id"])
        _started_marker(repo).write_text("", encoding="utf-8")  # another process wins in between
        return True

    monkeypatch.setattr(stage_wait, "_admit_halted_waiter", admit)
    assert stage_wait._start_cleared(repo, path, record) is None
    assert admitted == ["waiter"]
    assert stage_wait.read(repo, "waiter").get("started") is not True


def test_landed_waiter_is_started_but_never_stamped_resumed(repo) -> None:
    from coordinator_core.ask_spool import record as spool

    _waiter_repo(repo, waiter_marker="landed")
    run_token._wake_stage_waiters(repo, "b1")
    record = stage_wait.read(repo, "waiter")
    assert record["started"] is True and "resumed_by" not in record
    assert spool.list_pending(str(repo)) == []


def test_waiter_without_a_sizing_is_flagged_attention_never_resumed(repo) -> None:
    from coordinator_core.ask_spool import record as spool

    stage_wait.park(repo, "waiter", ["b1"], [], session_id="s1")
    run_token._wake_stage_waiters(repo, "b1")
    record = stage_wait.read(repo, "waiter")
    assert record["status"] == "attention" and record["attention"]["kind"] == "no_sizing"
    assert "resumed_by" not in record
    assert spool.list_pending(str(repo)) == []


def test_sweep_releases_a_waiter_parked_behind_a_landed_blocker_whose_token_is_still_held(repo) -> None:
    from coordinator_core.ask_spool import record as spool

    run_token.mint(repo, "b1", "scratch/warp/b1.mjs")
    assert run_token.is_live(repo, "b1")
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (record_dir(repo, "b1") / "halted.json").parent.mkdir(parents=True, exist_ok=True)
    (record_dir(repo, "b1") / "halted.json").write_text(json.dumps({"status": "landed", "sha": "c" * 40}), encoding="utf-8")
    _waiter_repo(repo)
    assert [w["run_id"] for w in run_token.sweep_terminal_waiters(repo)] == ["waiter"]
    assert len(spool.list_pending(str(repo))) == 1
    record = stage_wait.read(repo, "waiter")
    assert record["started"] is True and record["woken_at"] and "resumed_by" not in record


def test_sweep_keeps_a_waiter_parked_behind_a_held_token_with_no_landed_marker(repo) -> None:
    run_token.mint(repo, "b1", "scratch/warp/b1.mjs")
    _waiter_repo(repo)
    assert run_token.sweep_terminal_waiters(repo) == []
    assert stage_wait.read(repo, "waiter")["started"] is False


def test_escrowed_launcher_child_is_stamped_resumed_with_no_entry(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool import record as spool

    _waiter_repo(repo, waiter_marker="halted")
    monkeypatch.setattr(run_token, "escrowed", lambda root, run_id: {"run_id": run_id})
    run_token._wake_stage_waiters(repo, "b1")
    record = stage_wait.read(repo, "waiter")
    assert record["started"] is True and record["resumed_by"] == "engine"
    assert spool.list_pending(str(repo)) == []


def _rehalt_marker(repo: Path, run_id: str, kind: str) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    marker = record_dir(repo, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": "halted", "halted": kind}), encoding="utf-8")


@pytest.mark.parametrize("branch", ["no-sizing", "escrowed"])
def test_staged_recovery_without_a_release_witness_starts_no_wave(repo, monkeypatch, branch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import SAME_REASON_REHALT

    _rehalt_marker(repo, "waiter", SAME_REASON_REHALT)
    sizing = _SIZING if branch == "escrowed" else None
    stage_wait.park(repo, "waiter", ["b1"], [], session_id="s1", sizing_rel=sizing)
    if branch == "escrowed":
        monkeypatch.setattr(run_token, "escrowed", lambda root, run_id: {"run_id": run_id})
    assert stage_wait.wake_on_end(repo, "b1") == []
    record = stage_wait.read(repo, "waiter")
    assert record["started"] is False and not _started_marker(repo).exists()


def test_staged_recovery_with_a_release_witness_starts_its_wave(repo) -> None:
    from coordinator_core.ask_spool import record as spool

    _waiter_repo(repo, waiter_marker="halted")
    run_token._wake_stage_waiters(repo, "b1")
    assert stage_wait.read(repo, "waiter")["started"] is True
    assert len(spool.list_pending(str(repo))) == 1


def _park_on_holder(repo: Path, waiter: str = "w1", holder: str = "h1", writes=("a.py",)) -> None:
    stage_wait.park(repo, waiter, [{"kind": "run_landed", "ref": holder}], list(writes), session_id="s1")


def _owner(monkeypatch: pytest.MonkeyPatch, owners: dict) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda root, path, *, exclude_run_id, include_waiting=False: {"run_id": owners.get(path), "state": None},
    )


def test_release_on_holder_release_starts_an_uncontended_waiter(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _park_on_holder(repo)
    _owner(monkeypatch, {})
    acted = stage_wait.release_on_holder_release(repo, "h1")
    assert [(a["waiter"], a["owner"], a["action"], a["started"]) for a in acted] == [("w1", "h1", "release-uncontended", True)]
    record = stage_wait.read(repo, "w1")
    assert record["started"] is True and record["proceeded_without"] == ["h1"] and record["blockers"] == []


def test_release_on_holder_release_keeps_a_waiter_with_a_live_owned_path(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _park_on_holder(repo, writes=("a.py", "b.py"))
    _owner(monkeypatch, {"b.py": "live-run"})
    before = stage_wait.read(repo, "w1")
    acted = stage_wait.release_on_holder_release(repo, "h1")
    assert acted == [{"waiter": "w1", "owner": "h1", "action": "still-held"}]
    assert stage_wait.read(repo, "w1") == before and not before["started"]


def test_release_on_holder_release_ignores_other_holders_and_started_waiters(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _park_on_holder(repo, "w1", "other")
    _park_on_holder(repo, "w2", "h1")
    _owner(monkeypatch, {})
    assert [a["waiter"] for a in stage_wait.release_on_holder_release(repo, "h1")] == ["w2"]
    assert stage_wait.read(repo, "w1")["started"] is False
    assert stage_wait.release_on_holder_release(repo, "h1") == []


def test_release_on_holder_release_reports_a_withheld_start_as_not_started(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_hold

    _park_on_holder(repo)
    _owner(monkeypatch, {})
    monkeypatch.setattr(run_hold, "blocks_launch", lambda root, run_id: True)
    acted = stage_wait.release_on_holder_release(repo, "h1")
    assert [(a["action"], a["started"]) for a in acted] == [("release-uncontended", False)]
    assert stage_wait.read(repo, "w1")["started"] is False


def test_release_on_holder_release_keeps_a_waiter_with_no_writes(repo) -> None:
    _park_on_holder(repo, writes=())
    acted = stage_wait.release_on_holder_release(repo, "h1")
    assert [a["action"] for a in acted] == ["still-held"]
    assert stage_wait.read(repo, "w1")["started"] is False


def test_release_on_holder_release_with_an_empty_holder_acts_on_nothing(repo) -> None:
    _park_on_holder(repo)
    assert stage_wait.release_on_holder_release(repo, "") == []
    assert stage_wait.read(repo, "w1")["started"] is False


def _legacy_waiter(repo: Path, waiter: str = "w1", holder: str = "h1", writes=("a.py",)) -> Path:
    """A `parked` halt marker naming `waits_on`, a manifest footprint and no stage-wait record file."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    directory = record_dir(repo, waiter)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "parked", "waits_on": [holder], "run_id": waiter}), encoding="utf-8",
    )
    (directory / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": list(writes)}]}), encoding="utf-8")
    return directory


def test_a_legacy_parked_marker_reads_as_a_run_end_wait_with_the_manifest_writes(repo) -> None:
    _legacy_waiter(repo, writes=("a.py", "b.py"))
    record = stage_wait.read(repo, "w1")
    assert record["legacy_marker"] is True and record["started"] is False
    assert record["typed_blockers"] == [{"kind": "run_end", "ref": "h1"}] and record["writes"] == ["a.py", "b.py"]
    assert not stage_wait._path(repo, "w1").exists()


def test_release_on_holder_release_starts_an_uncontended_legacy_marker_waiter(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _legacy_waiter(repo)
    _owner(monkeypatch, {})
    acted = stage_wait.release_on_holder_release(repo, "h1")
    assert [(a["waiter"], a["action"], a["started"], a["legacy_marker"]) for a in acted] == [
        ("w1", "release-uncontended", True, True),
    ]
    record = stage_wait.read(repo, "w1")
    assert record["started"] is True and record["proceeded_without"] == ["h1"] and "legacy_marker" not in record


def test_release_on_holder_release_keeps_a_legacy_marker_waiter_with_a_live_owned_path(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _legacy_waiter(repo, writes=("a.py", "b.py"))
    _owner(monkeypatch, {"b.py": "live-run"})
    marker = (directory / "halted.json").read_bytes()
    acted = stage_wait.release_on_holder_release(repo, "h1")
    assert acted == [{"waiter": "w1", "owner": "h1", "action": "still-held"}]
    assert not stage_wait._path(repo, "w1").exists() and (directory / "halted.json").read_bytes() == marker


def test_releasing_a_legacy_marker_waiter_writes_nothing_under_the_holders_run_dir(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _legacy_waiter(repo, holder="e08da7")
    holder_dir = record_dir(repo, "e08da7")
    holder_dir.mkdir(parents=True, exist_ok=True)
    (holder_dir / "halted.json").write_text(json.dumps({"status": "halted", "halted": "died_mid_stage"}), encoding="utf-8")
    before = {p.name: p.read_bytes() for p in holder_dir.iterdir()}
    _owner(monkeypatch, {})
    acted = stage_wait.release_on_holder_release(repo, "e08da7")
    assert [(a["waiter"], a["action"]) for a in acted] == [("w1", "release-uncontended")]
    assert stage_wait.read(repo, "w1")["started"] is True
    assert {p.name: p.read_bytes() for p in holder_dir.iterdir()} == before


_CBF9A7_FIXTURE = Path("D:/example-game-workbench-repo-data/run-scratch/debug-evidence/cbf9a7-park-repro.json")


@pytest.mark.skipif(not _CBF9A7_FIXTURE.is_file(), reason="cbf9a7 park-repro fixture not on this machine")
def test_the_cbf9a7_legacy_parked_marker_resolves_from_the_recorded_fixture(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    fixture = json.loads(_CBF9A7_FIXTURE.read_text(encoding="utf-8"))
    waiter, holder = fixture["run_id"], fixture["declared_waits_on"][0]
    path = fixture["exact_path_intersection"]
    _legacy_waiter(repo, waiter=waiter, holder=holder, writes=(path,))
    holder_dir = record_dir(repo, holder)
    holder_dir.mkdir(parents=True, exist_ok=True)
    (holder_dir / "halted.json").write_text(
        json.dumps({"status": "halted", "reason": fixture["peer_reason"]}), encoding="utf-8",
    )
    before = {p.name: p.read_bytes() for p in holder_dir.iterdir()}
    record = stage_wait.read(repo, waiter)
    assert record["legacy_marker"] is True and record["typed_blockers"] == [{"kind": "run_end", "ref": holder}]
    _owner(monkeypatch, {})
    acted = stage_wait.release_on_holder_release(repo, holder)
    assert [(a["waiter"], a["action"]) for a in acted] == [(waiter, "release-uncontended")]
    assert stage_wait.read(repo, waiter)["started"] is True
    assert {p.name: p.read_bytes() for p in holder_dir.iterdir()} == before


def _pass_fixture(repo, monkeypatch, holders, started=()):
    from coordinator_core.ops.dispatch_emit import blocker_check, halt_pauses

    sizing = "state/sizings/x.yaml"
    pauses = [halt_pauses.Pause(h, "parked", sizing, "", "2026-12-03T00:00:00Z") for h in holders]
    monkeypatch.setattr(halt_pauses, "open_pauses", lambda root: pauses)
    for index, holder in enumerate(holders):
        waiter = f"waiter{index}"
        stage_wait.park(repo, waiter, [holder], [])
        if waiter in started:
            path = stage_wait._path(repo, waiter)
            record = json.loads(path.read_text(encoding="utf-8"))
            record["started"] = True
            path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    return blocker_check


def test_one_resume_pass_takes_the_registry_snapshot_once_and_drops_it(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import harness_registry, liveness

    holders = [f"holder{i}" for i in range(6)]
    blocker_check = _pass_fixture(repo, monkeypatch, holders)
    snapshots = []

    def snapshot():
        snapshots.append(1)
        return {}

    def run_end(root, owner, *args, **kwargs):
        liveness._registry_snapshot_cache = None  # defeat the TTL memo: only the pass scope may share a read
        liveness._cached_registry_lookup(owner)
        liveness._cached_registry_lookup(owner)
        return blocker_check.Verdict(blocker_check.LIVE, {})

    monkeypatch.setattr(harness_registry, "snapshot", snapshot)
    monkeypatch.setattr(blocker_check, "_run_end", run_end)
    stage_wait.resume_halted_holders(repo)
    assert len(snapshots) == 1
    assert liveness._scope_snapshot is None and liveness._scope_depth == 0 and not liveness._scope_verdicts
    snapshots.clear()
    run_end(repo, "outside")
    run_end(repo, "outside")
    assert len(snapshots) == 2


def test_resume_pass_skips_started_waits_without_a_full_record_read(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    holders = [f"holder{i}" for i in range(4)]
    blocker_check = _pass_fixture(repo, monkeypatch, holders, started={"waiter0", "waiter1", "waiter2"})
    monkeypatch.setattr(blocker_check, "_run_end", lambda *a, **k: blocker_check.Verdict(blocker_check.LIVE, {}))
    stage_wait._SETTLED.clear()
    reads = []
    real = stage_wait.read
    monkeypatch.setattr(stage_wait, "read", lambda root, run_id: (reads.append(run_id), real(root, run_id))[1])
    stage_wait.resume_halted_holders(repo)
    assert {r for r in reads if r.startswith("waiter")} == {"waiter3"}
    reads.clear()
    stage_wait.resume_halted_holders(repo)
    assert {r for r in reads if r.startswith("waiter")} == {"waiter3"}
    assert len(stage_wait._SETTLED) == 3


def test_a_settled_wait_that_is_rewritten_unstarted_is_read_again(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker_check = _pass_fixture(repo, monkeypatch, ["holder0"], started={"waiter0"})
    monkeypatch.setattr(blocker_check, "_run_end", lambda *a, **k: blocker_check.Verdict(blocker_check.LIVE, {}))
    stage_wait._SETTLED.clear()
    path = stage_wait._path(repo, "waiter0")
    assert stage_wait._settled(path) is True
    record = json.loads(path.read_text(encoding="utf-8"))
    record["started"] = False
    record["padding"] = "x" * 11
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    assert stage_wait._settled(path) is False


def _wake(repo, blocker="first"):
    return stage_wait.wake_on_end(repo, blocker)


def _pending(repo):
    from coordinator_core.ask_spool import record as spool

    return spool.list_pending(str(repo))


def _drain(repo):
    """Stand in for the drainer: every pending entry is minted."""
    from coordinator_core.ask_spool import record as spool

    for sid in _pending(repo):
        assert spool.claim(str(repo), sid)
        spool.mark_minted(str(repo), sid)


def _again(repo, blocker="first", session="s1"):
    return stage_wait.park(repo, "waiter", [blocker], ["a.py"], session_id=session, sizing_rel="state/sizings/w.yaml")


def test_a_run_woken_once_and_parked_again_wakes_again(repo):
    for blocker in ("first", "second", "third"):
        _again(repo, blocker)
        (woken,) = _wake(repo, blocker)
        assert run_token._resume_stage_waiter(repo, woken) is True
        assert len(_pending(repo)) == 1 and _wake(repo, blocker) == []
        _drain(repo)
        time.sleep(1.01 - time.time() % 1)  # the refire's identity is per second


def test_a_park_between_a_start_and_its_refire_starts_nothing_until_that_refire_is_gone(repo, monkeypatch):
    _again(repo)
    (woken,) = _wake(repo)
    _again(repo)
    assert _wake(repo) == [] and _pending(repo) == []
    assert run_token._resume_stage_waiter(repo, woken) is True
    assert len(_pending(repo)) == 1
    assert _wake(repo) == [] and len(_pending(repo)) == 1
    _drain(repo)
    assert [r["run_id"] for r in _wake(repo)] == ["waiter"]


def test_a_refire_queued_by_another_session_holds_the_next_start(repo):
    _again(repo)
    assert run_token._resume_stage_waiter(repo, _wake(repo)[0]) is True
    _again(repo, session="s2")
    assert _wake(repo) == [] and len(_pending(repo)) == 1
    _drain(repo)
    assert len(_wake(repo)) == 1


@pytest.mark.parametrize("record", ["none", "unstarted"])
def test_a_start_marker_from_an_older_engine_does_not_block_a_new_park(repo, record):
    import os

    if record == "unstarted":
        _again(repo)
    marker = stage_wait._path(repo, "waiter").with_suffix(".started")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    os.utime(marker, (1000.0, 1000.0))
    assert _again(repo)["start_gen"] == 1
    assert [r["run_id"] for r in _wake(repo)] == ["waiter"]


def test_a_start_whose_process_died_before_its_refire_holds_the_next_one_only_for_a_while(repo, monkeypatch):
    _again(repo)
    assert _wake(repo)
    _again(repo)
    assert _wake(repo) == []
    monkeypatch.setattr(stage_wait, "START_SETTLE_S", 0.0)
    assert [r["run_id"] for r in _wake(repo)] == ["waiter"]


def test_a_claimed_halted_waiter_queues_no_recovery(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _again(repo)
    halted_run.write_halt_marker(record_dir(repo, "waiter"), halted="parked", sizing_rel="state/sizings/w.yaml")
    path = stage_wait._path(repo, "waiter")
    assert stage_wait._claim_start(path, stage_wait.read(repo, "waiter"))
    monkeypatch.setattr(stage_wait, "_spool_holder_recovery", lambda *a, **k: pytest.fail("queued a recovery"))
    assert _wake(repo) == []


def test_clear_removes_every_start_marker(repo):
    for blocker in ("first", "second"):
        _again(repo, blocker)
        run_token._resume_stage_waiter(repo, _wake(repo, blocker)[0])
        _drain(repo)
    stage_wait.clear(repo, "waiter")
    assert list(stage_wait._wait_dir(repo).iterdir()) == []
