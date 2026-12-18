"""workflow.cancel: marks a live run cancelled, drops its index row and claims, stays refire-resumable."""

import json

import pytest

from coordinator_core import _settings_home
from coordinator_core.ops.dispatch_emit import halt_refire, halted_run as hr, live_run_index as idx, run_cancel
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

SIZING = "state/sizings/2026-11/2026-11-15-foo.yaml"
RUN = "warp-2026-11-15-aaaaaa-1-foo-20261115T000000-bbbbbb"


@pytest.fixture(autouse=True)
def _isolated_machine_local(tmp_path, monkeypatch):
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "ml-home")


def _root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _run_dir(root, run=RUN):
    d = root / RECORD_DIR_ROOT / run
    d.mkdir(parents=True)
    return d


def _live_run(root, run=RUN):
    """A live run: a record dir bound to a sizing through run.json, indexed with a claim marker."""
    d = _run_dir(root, run)
    (d / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    assert idx.claim(root, run, ["a.py"]) == {}
    return d


def _cancel(root, **params):
    return run_cancel._handler({"run_id": RUN, **params}, repo_root=root)


def test_cancelled_check_reads_cancel_marker_and_fails_open(tmp_path):
    root = _root(tmp_path)
    check = lambda run=RUN: run_cancel._cancelled_check_handler({"run_id": run}, repo_root=root)  # noqa: E731
    assert check() == {"cancelled": False, "run_id": RUN}
    _live_run(root)
    assert check() == {"cancelled": False, "run_id": RUN}
    _cancel(root)
    reply = check()
    assert reply["cancelled"] is True and reply["run_id"] == RUN and "cancelled by workflow.cancel" in reply["error"]
    assert run_cancel.cancelled_stop(root, RUN) == reply
    assert "error" in run_cancel._cancelled_check_handler({"run_id": "../x"}, repo_root=root)
    assert "error" in run_cancel._cancelled_check_handler({"run_id": RUN}, repo_root=None)


def test_cancelled_stop_returns_none_for_a_corrupt_marker(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    (d / hr.HALTED_FILE).write_text("{not json", encoding="utf-8")
    assert run_cancel.cancelled_stop(root, RUN) is None


def test_cancel_writes_cancelled_halt_with_refire_next_action(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    reply = _cancel(root, reason="PM stopped it")
    assert reply["ok"] is True and reply["halted"] == "cancelled" and reply["already_cancelled"] is False
    marker = json.loads((d / hr.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["status"] == hr.STATUS_HALTED and marker["halted"] == run_cancel.CANCELLED
    assert marker["sizing_rel"] == SIZING and marker["reason"] == "PM stopped it"
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert marker["next_action"]["resume"]["run_id"] == RUN


def test_cancel_drops_index_row_and_releases_claims(tmp_path):
    root = _root(tmp_path)
    _live_run(root)
    assert RUN in idx.read(root, 1000)
    assert idx.run_holds_no_claim(root, RUN) is False
    assert _cancel(root)["ok"] is True
    assert RUN not in idx.read(root, 1000)
    assert idx.run_holds_no_claim(root, RUN) is True


def test_cancelled_refusal_reads_the_marker(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    assert run_cancel.cancelled_refusal(d) is None
    _cancel(root)
    assert RUN in run_cancel.cancelled_refusal(d)
    assert hr.mark_resumed(d) is True
    assert run_cancel.cancelled_refusal(d) is None


def test_cancelled_refusal_ignores_other_halts_and_absent_marker(tmp_path):
    d = tmp_path / "run"
    assert run_cancel.cancelled_refusal(d) is None
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert run_cancel.cancelled_refusal(d) is None


def test_refire_resolves_the_cancelled_run(tmp_path):
    root = _root(tmp_path)
    _live_run(root)
    _cancel(root)
    assert hr.halted_run_to_resume(root, SIZING, run_id=RUN) == RUN


def test_cancel_is_idempotent(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    _cancel(root, reason="first")
    first = (d / hr.HALTED_FILE).read_text(encoding="utf-8")
    reply = _cancel(root, reason="second")
    assert reply["ok"] is True and reply["already_cancelled"] is True
    assert (d / hr.HALTED_FILE).read_text(encoding="utf-8") == first


def test_unknown_run_is_a_typed_error(tmp_path):
    root = _root(tmp_path)
    assert "unknown run" in _cancel(root)["error"]
    assert not (root / RECORD_DIR_ROOT / RUN).exists()


def test_unsafe_run_id_is_refused(tmp_path):
    root = _root(tmp_path)
    assert "error" in run_cancel._handler({"run_id": "../x"}, repo_root=root)


def _fire(root, run, **extra):
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    fire_id = (run.replace("-", "") + "0" * 32)[:32]
    record = {"fire_id": fire_id, "run_id": run, "state": "running", "pid": 100, "pid_birth": 5000.0, **extra}
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return registry / f"{fire_id}.json"


def _mark_status(d, status):
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    marker = json.loads((d / hr.HALTED_FILE).read_text(encoding="utf-8"))
    (d / hr.HALTED_FILE).write_text(json.dumps({**marker, "status": status}), encoding="utf-8")


def _supersede(root, old, new):
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as afc

    path = root / afc.superseded_rel(old)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({afc.SUPERSEDED_BY_KEY: new}), encoding="utf-8")


def _fake_ps(monkeypatch, record_path):
    from coordinator_core.ops.dispatch_emit import fire_stop
    from coordinator_core.ops.dispatch_emit.tests.test_fire_stop import FakePs, _argv

    ps = FakePs({100: {"ppid": 1, "argv": _argv(record_path), "created": 5000.0}})
    real = fire_stop.stop_run_fires
    monkeypatch.setattr(fire_stop, "stop_run_fires", lambda r, run: real(r, run, ps))
    return ps


OUTER = "ask-20261215T100000-aaaaaa"
CHILD = "ask-20261215T110000-bbbbbb"


def test_superseded_run_with_live_fire_is_cancelled_and_stopped(tmp_path, monkeypatch):
    root = _root(tmp_path)
    d = _live_run(root)
    _mark_status(d, "superseded")
    _supersede(root, RUN, CHILD)
    _run_dir(root, CHILD)
    path = _fire(root, RUN)
    ps = _fake_ps(monkeypatch, path)
    reply = _cancel(root)
    assert reply["ok"] is True and reply["stopped"] is True and reply["stopped_pids"] == [100], reply
    assert ps.ended == [100]
    assert json.loads((d / hr.HALTED_FILE).read_text(encoding="utf-8"))["halted"] == "cancelled"


def test_ask_id_cancel_stops_the_fire_held_by_a_lineage_member(tmp_path, monkeypatch):
    root = _root(tmp_path)
    outer = _run_dir(root, OUTER)
    _mark_status(outer, "superseded")
    child = _run_dir(root, CHILD)
    (child / "run.json").write_text(json.dumps({"resumes_ask": OUTER}), encoding="utf-8")
    path = _fire(root, CHILD)
    ps = _fake_ps(monkeypatch, path)
    assert run_cancel.lineage_fire_runs(root, OUTER) == []
    _supersede(root, OUTER, CHILD)
    assert run_cancel.lineage_fire_runs(root, OUTER) == [CHILD]
    reply = run_cancel._handler({"run_id": OUTER}, repo_root=root)
    assert reply["ok"] is True and reply["stopped"] is True and reply["lineage_cancelled"] == [CHILD], reply
    assert ps.ended == [100]
    assert json.loads((child / hr.HALTED_FILE).read_text(encoding="utf-8"))["halted"] == "cancelled"


def test_lineage_walk_is_cycle_safe(tmp_path):
    root = _root(tmp_path)
    a = _run_dir(root, OUTER)
    b = _run_dir(root, CHILD)
    (a / "run.json").write_text(json.dumps({"resumed_from": CHILD}), encoding="utf-8")
    (b / "run.json").write_text(json.dumps({"resumed_from": OUTER}), encoding="utf-8")
    _fire(root, CHILD)
    assert run_cancel.lineage_fire_runs(root, OUTER) == [CHILD]
    _supersede(root, OUTER, CHILD)
    _supersede(root, CHILD, OUTER)
    assert run_cancel.lineage_fire_runs(root, OUTER) == [CHILD]


def test_exited_fire_does_not_make_a_superseded_run_cancellable(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    _mark_status(d, "superseded")
    _fire(root, RUN, state="exited")
    before = (d / hr.HALTED_FILE).read_text(encoding="utf-8")
    assert "superseded" in _cancel(root)["error"]
    assert (d / hr.HALTED_FILE).read_text(encoding="utf-8") == before


def test_cancelled_check_answers_a_superseded_run_and_a_cancelled_successor(tmp_path):
    root = _root(tmp_path)
    check = lambda run: run_cancel._cancelled_check_handler({"run_id": run}, repo_root=root)  # noqa: E731
    outer = _run_dir(root, OUTER)
    _run_dir(root, CHILD)
    assert check(OUTER) == {"cancelled": False, "run_id": OUTER}
    _supersede(root, OUTER, CHILD)
    reply = check(OUTER)
    assert reply["cancelled"] is True and "superseded" in reply["error"]
    (root / "scratch" / "warp" / OUTER / "superseded.json").unlink()
    _mark_status(outer, "superseded")
    assert check(OUTER)["cancelled"] is True
    assert check(CHILD) == {"cancelled": False, "run_id": CHILD}


def test_cancelled_check_follows_the_successor_chain_to_a_cancelled_run(tmp_path):
    root = _root(tmp_path)
    third = "ask-20261215T120000-cccccc"
    _run_dir(root, OUTER)
    _run_dir(root, CHILD)
    _run_dir(root, third)
    _supersede(root, OUTER, CHILD)
    _supersede(root, CHILD, third)
    run_cancel._handler({"run_id": third}, repo_root=root)
    reply = run_cancel._cancelled_check_handler({"run_id": OUTER}, repo_root=root)
    assert reply["cancelled"] is True and third in reply["error"], reply


@pytest.mark.parametrize("terminal", ["landed", "closed", "superseded"])
def test_ended_run_is_refused_and_untouched(tmp_path, terminal):
    root = _root(tmp_path)
    d = _live_run(root)
    _mark_status(d, terminal)
    before = (d / hr.HALTED_FILE).read_text(encoding="utf-8")
    assert terminal in _cancel(root)["error"]
    assert (d / hr.HALTED_FILE).read_text(encoding="utf-8") == before


def test_resumed_run_is_live_and_cancellable(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    hr.mark_resumed(d)
    assert _cancel(root)["ok"] is True
    assert json.loads((d / hr.HALTED_FILE).read_text(encoding="utf-8"))["halted"] == "cancelled"


def test_run_bound_to_no_sizing_is_cancelled(tmp_path):
    root = _root(tmp_path)
    d = _run_dir(root)
    assert idx.claim(root, RUN, ["a.py"]) == {}
    reply = _cancel(root)
    assert reply["ok"] is True and reply["halted"] == "cancelled" and reply["sizing"] is None
    assert reply["released"] is True and "error" not in reply
    marker = json.loads((d / hr.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["status"] == hr.STATUS_HALTED and marker["halted"] == run_cancel.CANCELLED
    assert marker["sizing_rel"] is None and "next_action" not in marker
    assert RUN not in idx.read(root, 1000)
    assert run_cancel.cancelled_refusal(d) is not None
    again = _cancel(root)
    assert again["ok"] is True and again["already_cancelled"] is True


def _own_birth():
    import psutil

    return psutil.Process().create_time()


def _stale(path):
    import os

    os.utime(path, (1_000_000.0, 1_000_000.0))


def _no_owner(monkeypatch):
    from coordinator_core.warm import owner_liveness

    monkeypatch.setattr(owner_liveness, "_pid_state", lambda pid: False)
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)


def test_exited_record_whose_owner_reads_live_holds_the_run_as_a_live_fire(tmp_path):
    import os

    root = _root(tmp_path)
    _run_dir(root, OUTER)
    _fire(root, OUTER, state="exited", pid=os.getpid(), pid_birth=_own_birth() + 2.0)
    assert run_cancel.lineage_fire_runs(root, OUTER) == [OUTER]


def test_exited_record_with_a_dead_owner_stays_exited(tmp_path, monkeypatch):
    import os

    root = _root(tmp_path)
    _run_dir(root, OUTER)
    _no_owner(monkeypatch)
    _fire(root, OUTER, state="exited", pid=os.getpid(), pid_birth=_own_birth())
    assert run_cancel.lineage_fire_runs(root, OUTER) == []


def test_exited_record_without_a_recorded_birth_is_never_re_judged_live(tmp_path):
    import os

    root = _root(tmp_path)
    _run_dir(root, OUTER)
    path = _fire(root, OUTER, state="exited", pid=os.getpid())
    record = json.loads(path.read_text(encoding="utf-8"))
    record.pop("pid_birth")
    path.write_text(json.dumps(record), encoding="utf-8")
    assert run_cancel.lineage_fire_runs(root, OUTER) == []


def test_revise_reads_a_resumed_run_with_a_live_owner_as_driven_not_refired(tmp_path, monkeypatch):
    import os

    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    root = _root(tmp_path)
    d = _live_run(root)
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    hr.mark_resumed(d)
    _fire(root, RUN, state="exited", pid=os.getpid(), pid_birth=_own_birth() + 2.0)
    assert rl._resumer_driving(root, RUN, d, hr) is True
    assert rl._run_driven(root, RUN, None, False, None) is True
    _no_owner(monkeypatch)
    assert rl._resumer_driving(root, RUN, d, hr) is False


def test_strict_params_refuse_unknown_keys_and_missing_run_id(tmp_path):
    root = _root(tmp_path)
    assert "error" in run_cancel._handler({"run_id": RUN, "bogus": 1}, repo_root=root)
    assert "error" in run_cancel._handler({}, repo_root=root)
    assert "error" in run_cancel._handler({"run_id": RUN}, repo_root=None)


def test_its_owner_reopens_a_cancelled_run_and_a_refire_then_resumes_it(tmp_path):
    """Example-Game-Repo 3c561b: a fire was cancelled to stop a bad recompose; the run's revisions and writes had to survive."""
    from coordinator_core.ops.dispatch_emit import resume_gate
    from coordinator_core.ops.dispatch_emit.requirements_ledger import _cancelled_note

    root = _root(tmp_path)
    d = _live_run(root)
    (d / "parked_rows.jsonl").write_text('{"row": "C8", "reason": "post-landing", "at": "t"}\n', encoding="utf-8")
    _cancel(root)
    with pytest.raises(resume_gate.ResumeRefused):
        resume_gate.check_terminal_markers(root, RUN)
    assert "reopen" in _cancelled_note(d)

    assert run_cancel.reopen(root, RUN, "continue with C7 accepted partial") is True

    resume_gate.check_terminal_markers(root, RUN)
    marker = hr.read_strict(d)
    assert marker["halted"] == run_cancel.REOPENED and "continue with C7" in marker["reason"]
    assert any(h.get("halted") == run_cancel.CANCELLED for h in marker.get("history", []))
    assert run_cancel.cancelled_refusal(d) is None and _cancelled_note(d) is None
    assert (d / "parked_rows.jsonl").exists()
    assert hr.halted_run_to_resume(root, SIZING, run_id=RUN) == RUN


def test_the_refire_of_a_reopened_run_reads_live_once_its_fire_runs(tmp_path):
    """Example-Game-Repo 3c561b: after the reopen, fire 4b9e71d6 was running, yet workflow.revise answered run_live false
    and handed back a refire, because the reopened halt never gave way to the fire that resumed it."""
    import os
    import time

    from coordinator_core.ops.workflow_fire.fire import _pid_birth

    root = _root(tmp_path)
    d = _live_run(root)
    _cancel(root)
    assert run_cancel.reopen(root, RUN, "continue") is True
    _fire(root, RUN, pid=os.getpid(), pid_birth=_pid_birth(os.getpid()), reserved_at=time.time() + 1)

    assert hr.supersede_if_resume_fire_live(root, RUN) is True
    assert hr.read_strict(d)["status"] == hr.STATUS_RESUMED


def test_reopen_of_a_run_that_is_not_cancelled_writes_nothing(tmp_path):
    root = _root(tmp_path)
    d = _live_run(root)
    assert run_cancel.reopen(root, RUN, "x") is False
    assert hr.read_strict(d) is None
