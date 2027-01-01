"""No live driver. The sender, mailbox, run records, eligibility and idle tick are real."""
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import roster
from coordinator_core.hooks.tests.test_handoff_start import (
    SID, _lost, _owner_start, _submitted, _sweep, ask_contract, auto_resume_gate, child, drain,
    private, ready, repo,  # noqa: F401
)
from coordinator_core.hooks.tests.test_handoff_start_recovery import _notes
from coordinator_core.ops.dispatch_emit import handoff_start, run_hold
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.warm import recovery_roots, server


def _paths(repo, run_id):
    folder = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "state" / "native-handoffs"
    return ask_contract.record_dir(repo, run_id) / handoff_start.READY, folder


def _one(folder):
    (ticket,) = folder.glob("*.json")
    return ticket


def _tick(monkeypatch, now):
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda *a: pytest.fail("unrelated drain"))
    return server._DrainTrigger(lambda: now).pending_tick([])


def _fires(monkeypatch):
    calls = []

    def pretend(path, **kw):
        calls.append((Path(path).name, kw))
        return {"fire_id": "fixture", "state": "running"}

    monkeypatch.setattr(fire, "fire_workflow", pretend)
    return calls


@pytest.mark.parametrize("bound", [False, True])
def test_real_workflow_on_a_fresh_repo_has_exactly_one_timed_start(repo, private, monkeypatch, bound):
    monkeypatch.setattr(auto_resume_gate, "since", lambda: time.time() - 36000)
    if bound:
        roster.bind("pilot", "claude", SID)
    run_id, spill = _submitted(repo, private, monkeypatch)
    marker, folder = _paths(repo, run_id)
    assert not marker.exists() and not list(folder.glob("*.json"))
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 0
    assert not recovery_roots.idle_eligible(repo)
    calls = _fires(monkeypatch)
    _tick(monkeypatch, time.time() + 895)
    assert not calls
    _tick(monkeypatch, time.time() + 902)
    assert len(calls) == 1
    script, params = calls[0]
    assert script == f"{run_id}.workflow.mjs" and params.get("notify_to") == SID
    assert params.get("args", {}).get("runToken")
    assert not list(folder.glob("*.json"))
    _lost(_owner_start(repo, run_id))
    _tick(monkeypatch, time.time() + 1800)
    _sweep(repo, lambda *args: pytest.fail("duplicate launch"), 3600)
    assert len(calls) == 1 and not recovery_roots.idle_eligible(repo)


def test_the_clock_begins_at_ready_and_is_not_reset_by_duplicate_delivery(repo, ready, monkeypatch):
    marker, folder = _paths(repo, ready)
    ticket = _one(folder)
    before = (marker.read_bytes(), ticket.read_bytes())
    assert all(b"runToken" not in data and b"args" not in data for data in before)
    with roster.workflow_recipient(SID):
        drain._native_handoff(repo, {}, ready, SID)
    assert before == (marker.read_bytes(), ticket.read_bytes())
    origin = json.loads(ticket.read_bytes())["ready_at"]
    # Simulate a late emit and a stage heartbeat that moved the directory mtime.
    os.utime(marker.parent, (origin + 850, origin + 850))
    calls = _fires(monkeypatch)
    _tick(monkeypatch, origin + 899.999)
    assert not calls
    _tick(monkeypatch, origin + 900)
    assert len(calls) == 1


@pytest.mark.parametrize("verdict", [(True, "stable-pid"), (False, "recency-window"), (False, "recency-window-mtime")])
def test_an_owner_that_may_be_there_is_told_once_and_nothing_starts(repo, ready, monkeypatch, verdict):
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: verdict)
    _, folder = _paths(repo, ready)
    origin = json.loads(_one(folder).read_bytes())["ready_at"]
    calls, before = _fires(monkeypatch), _notes()
    for later in (901, 1801, 7200):
        _tick(monkeypatch, origin + later)
    assert not calls and _one(folder)
    told = _notes()[len(before):]
    assert len(told) == 1 and ready in told[0]


@pytest.mark.skipif(os.name != "nt", reason="only Windows spells one drive two ways")
def test_a_sweep_that_spells_the_drive_in_the_other_case_starts_the_run(repo, ready):
    before = _notes()
    drive, rest = str(repo)[0], str(repo)[1:]
    calls = []
    _sweep(Path(drive.swapcase() + rest), lambda *a: calls.append(a) or {"fire_id": "fixture", "state": "running"})
    assert len(calls) == 1
    assert not any("could not be verified" in note for note in _notes()[len(before):])


@pytest.mark.parametrize("broken", ["gone", "torn", "mismatched", "script", "no-ticket"])
def test_the_pair_must_be_intact_and_the_owner_hears_once(repo, ready, monkeypatch, broken):
    marker, folder = _paths(repo, ready)
    ticket = _one(folder)
    before = _notes()
    if broken == "gone":
        marker.unlink()
    elif broken == "no-ticket":
        ticket.unlink()
    elif broken == "script":
        (repo / ask_contract.RUN_DIR_ROOT / f"{ready}.workflow.mjs").write_bytes(b"// different")
    elif broken == "torn":
        marker.write_bytes(b"{")
    else:
        data = json.loads(marker.read_bytes())
        marker.write_text(json.dumps(dict(data, ready_at=42)), encoding="utf-8")
    _tick(monkeypatch, time.time() + 902)
    _sweep(repo, lambda *a: pytest.fail("no proof"))
    _tick(monkeypatch, time.time() + 2000)
    extra = _notes()[len(before):]
    assert len(extra) == 1 and ready in extra[0]
    assert not list(folder.glob("*.json"))


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("reason", [
    "held", "unreadable-hold", "automatic", "closed", "superseded", "landed", "old", "refused", "stage-only",
])
def test_holds_and_closed_or_refused_runs_are_not_automatic_targets(repo, ready, monkeypatch, reason):
    marker, folder = _paths(repo, ready)
    assert _one(folder)
    before = _notes()
    if reason == "held":
        run_hold.write_hold(marker.parent, run_hold.HeldRun("holder", "fixture", "release"))
    elif reason == "unreadable-hold":
        (marker.parent / "held.json").write_bytes(b"{")
    elif reason == "automatic":
        hold = repo / ".coordinator-local/automatic-recovery.hold"
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.touch()
    elif reason == "old":
        monkeypatch.setattr(auto_resume_gate, "since", lambda: time.time() + 2)
    elif reason in ("refused", "stage-only"):
        sub = repo / ask_contract.RUN_DIR_ROOT / ready / "submission.json"
        data = json.loads(sub.read_bytes())
        data.update({"refused_call": data["tool_use_id"]} if reason == "refused" else {"stage_only": True})
        sub.write_text(json.dumps(data), encoding="utf-8")
    else:
        (marker.parent / "halted.json").write_text(json.dumps({"status": reason}), encoding="utf-8")
    _tick(monkeypatch, time.time() + 901)
    _sweep(repo, lambda *args: pytest.fail("held or ended"))
    assert before == _notes()
    if reason in ("closed", "landed", "superseded"):
        assert not list(folder.glob("*.json"))
    if reason == "automatic":
        assert _owner_start(repo, ready)["ok"]


def test_nothing_is_queued_for_an_old_unmarked_workflow(repo, ready, monkeypatch):
    marker, folder = _paths(repo, ready)
    marker.unlink()
    _one(folder).unlink()
    before = _notes()
    _sweep(repo, lambda *args: pytest.fail("legacy Workflow"), 3800)
    assert _tick(monkeypatch, time.time() + 3800) is False and before == _notes()


def test_the_private_ticket_lives_one_day_and_causes_only_a_notice_then(repo, ready, monkeypatch):
    marker, folder = _paths(repo, ready)
    before = _notes()
    _tick(monkeypatch, time.time() + 86401)
    _tick(monkeypatch, time.time() + 87001)
    _sweep(repo, lambda *args: pytest.fail("expired"), 87001)
    assert not list(folder.glob("*.json"))
    extra = _notes()[len(before):]
    assert len(extra) == 1 and ready in extra[0]


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("kind", ["run", "checkout"])
def test_the_handoff_clock_counts_only_time_outside_a_hold(repo, ready, monkeypatch, kind):
    marker, folder = _paths(repo, ready)
    proof = marker.read_bytes()
    origin = json.loads(proof)["ready_at"]
    if kind == "run":
        hold = run_hold.write_hold(marker.parent, run_hold.HeldRun("holder", "fixture", "release"))
    else:
        hold = repo / ".coordinator-local/automatic-recovery.hold"
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.touch()
    os.utime(hold, (origin + 120, origin + 120))
    calls = _fires(monkeypatch)
    before = _notes()
    released = origin + 172800
    _tick(monkeypatch, released - 60)
    _sweep(repo, lambda *a: pytest.fail("held"), 172760)
    assert _one(folder).exists() and marker.read_bytes() == proof
    assert not calls and before == _notes()
    if kind == "run":
        run_hold.clear_hold(marker.parent)
    else:
        hold.unlink()
    _tick(monkeypatch, released)
    _tick(monkeypatch, released + 779)
    assert not calls and before == _notes() and marker.read_bytes() == proof
    _tick(monkeypatch, released + 781)
    _tick(monkeypatch, released + 1900)
    assert len(calls) == 1
    assert not list(folder.glob("*.json"))


@pytest.mark.auto_resume_live
def test_pre_grant_hold_time_does_not_delay_a_later_owner_reminder(repo, ready, monkeypatch):
    from types import SimpleNamespace

    marker, folder = _paths(repo, ready)
    origin = json.loads(marker.read_bytes())["ready_at"]
    hold = repo / ".coordinator-local/automatic-recovery.hold"
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.touch()
    calls = _fires(monkeypatch)
    before = _notes()
    _tick(monkeypatch, origin + 92000)
    hold.unlink()
    _tick(monkeypatch, origin + 92100)
    monkeypatch.setattr(handoff_start, "time", SimpleNamespace(time=lambda: origin + 92200))
    assert _owner_start(repo, ready)["ok"]
    _tick(monkeypatch, origin + 93099)
    assert _notes() == before
    _tick(monkeypatch, origin + 93101)
    assert not calls and len(_notes()) == len(before) + 1
    assert not list(folder.glob("*.json"))


def test_an_owner_start_blocks_the_15_minute_timer_even_without_a_roster(repo, ready, monkeypatch):
    marker, folder = _paths(repo, ready)
    assert _owner_start(repo, ready)["ok"]
    before = _notes()
    _tick(monkeypatch, time.time() + 902)
    _tick(monkeypatch, time.time() + 1802)
    extra = _notes()[len(before):]
    assert len(extra) == 1 and ready in extra[0] and "dispatch.minted_run" in extra[0]
    assert not list(folder.glob("*.json"))


def test_a_checkout_that_went_away_cannot_be_recreated(repo, ready, monkeypatch, tmp_path):
    marker, folder = _paths(repo, ready)
    assert _one(folder)
    monkeypatch.chdir(tmp_path)
    repo.rename(tmp_path / "moved")
    _tick(monkeypatch, time.time() + 901)
    assert not repo.exists() and not list(folder.glob("*.json"))


def test_the_regular_sweep_cannot_race_the_exact_handoff(repo, ready, monkeypatch):
    marker, folder = _paths(repo, ready)
    assert _one(folder)
    assert _sweep(repo, lambda *a: {"fire_id": "ok", "state": "running"})["refired"] == 1
    _tick(monkeypatch, time.time() + 902)
    assert not list(folder.glob("*.json"))
    _lost(_owner_start(repo, ready))


GEM = "22221111-aaaa-4222-8999-a12345678901"
NEW = "77771111-bbbb-4333-8999-b12345678901"


def _grant(repo, run_id, monkeypatch, verdict):
    from coordinator_core.session import host_session_registry
    from coordinator_core.warm import owner_liveness

    roster.bind("group-em", "claude", GEM)
    monkeypatch.setattr(drain, "_gem_session", lambda: GEM)
    rows = {
        SID: {"session_id": SID, "pid": 33333, "start_epoch": 100.5, "role": "em", "provider": "claude"},
        NEW: {"session_id": NEW, "pid": 44444, "start_epoch": 200.5, "role": "em", "provider": "claude"},
    }
    monkeypatch.setattr(host_session_registry, "lookup", rows.get)
    monkeypatch.setattr(host_session_registry, "lookup_claude", lambda sid: None)
    assert _owner_start(repo, run_id)["ok"]
    if verdict != "live":
        rows.pop(SID)
    monkeypatch.setattr(owner_liveness, "_pid_state", lambda pid: {"dead": False, "unknown": None}.get(verdict, True))
    monkeypatch.setattr(owner_liveness, "_pid_birth", lambda pid: None if verdict == "unknown" else (100.5 if pid == 33333 else 200.5))
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)
    monkeypatch.setattr("coordinator_core.warm.live_runs.owner_live", lambda sid: sid in rows)
    return rows


def _as_main(repo, run_id, sid=NEW, **env):
    from coordinator_core.ops.dispatch_emit import minted_run
    from coordinator_core.session.caller_env import bind_caller_env
    from coordinator_core.session.core import session_identity_override, warm_served_request

    with warm_served_request(), bind_caller_env(env), session_identity_override(sid):
        return minted_run._handler({"run_id": run_id, "action": "start"}, repo)


@pytest.mark.parametrize("verdict", ["dead", "live", "unknown"])
def test_owner_notice_and_explicit_takeover_need_positive_evidence(repo, ready, monkeypatch, verdict):
    from coordinator_core.agent_pipe.contract import mailbox_path
    from coordinator_core.hooks.tests.test_handoff_start_recovery import _age, _record

    before = _notes()
    _grant(repo, ready, monkeypatch, verdict)
    _age(repo, ready, 58)
    _lost(_as_main(repo, ready))
    _age(repo, ready, 61)
    _lost(_as_main(repo, ready, COORDINATOR_AGENT_WORKER="1"))
    _tick(monkeypatch, time.time() + 910)
    _tick(monkeypatch, time.time() + 1010)
    extra = _notes()[len(before):]
    gem = mailbox_path(GEM)
    rows = [json.loads(row)["content"] for row in gem.read_bytes().splitlines()] if gem.exists() else []
    assert len(extra) == int(verdict != "dead")
    assert len(rows) == int(verdict != "live")
    assert all(ready in line and "dispatch.minted_run" in line for line in extra + rows)
    if verdict == "dead":
        assert "main session" in rows[0]
        assert _as_main(repo, ready)["ok"]
        assert json.loads(_record(repo, ready).read_bytes())["owner"] == NEW
        _lost(_as_main(repo, ready))
        _age(repo, ready, 61)
        _lost(_owner_start(repo, ready))
        assert _as_main(repo, ready)["ok"]
    else:
        _lost(_as_main(repo, ready))
        assert _owner_start(repo, ready)["ok"]


@pytest.mark.parametrize("blocker", ["held", "started", "returned", "unknown-caller"])
def test_even_a_gone_owner_does_not_release_a_protected_start(repo, ready, monkeypatch, blocker):
    from coordinator_core.hooks.tests.test_handoff_start_recovery import _age
    from coordinator_core.ops.dispatch_emit import staged_stall

    rows = _grant(repo, ready, monkeypatch, "dead")
    _age(repo, ready, 61)
    if blocker == "held":
        run_hold.write_hold(ask_contract.record_dir(repo, ready), run_hold.HeldRun("owner", "fixture", "release"))
    elif blocker == "started":
        monkeypatch.setattr(staged_stall, "fire_progress_epoch", lambda *args: 10)
    elif blocker == "returned":
        rows[SID] = {"session_id": SID, "pid": 55555, "start_epoch": 300, "role": "em"}
    else:
        rows[NEW]["role"] = "unknown"
    answer = _as_main(repo, ready)
    assert not answer["ok"] and not answer.get("fire_params")


def test_no_host_birth_no_inferred_death(repo, ready, monkeypatch):
    from coordinator_core.hooks.tests.test_handoff_start_recovery import _age
    from coordinator_core.session import host_session_registry
    from coordinator_core.warm import owner_liveness

    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: None)
    monkeypatch.setattr(host_session_registry, "lookup_claude", lambda sid: None)
    assert _owner_start(repo, ready)["ok"]
    _age(repo, ready, 75)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: {"session_id": NEW, "role": "em"} if sid == NEW else None)
    monkeypatch.setattr(owner_liveness, "_pid_state", lambda pid: False)
    _lost(_as_main(repo, ready))


def test_a_persistent_listener_wakes_at_the_ready_deadline(repo, ready, monkeypatch):
    marker, _ = _paths(repo, ready)
    when = json.loads(marker.read_bytes())["ready_at"] + 900
    clock = [when - 1]
    trigger = server._DrainTrigger(lambda: clock[0])
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    calls = _fires(monkeypatch)
    trigger.pending_tick([])
    assert not calls
    clock[0] = when
    trigger.pending_tick([])
    assert len(calls) == 1


def test_an_exact_batch_gets_another_visit_and_an_empty_folder_costs_one_stat(tmp_path, monkeypatch):
    from coordinator_core.ask_spool import handoff_watch

    calls = []
    pending = handoff_watch.Pending()
    tickets = tmp_path / "tickets"
    tickets.mkdir()
    monkeypatch.setattr(handoff_watch, "directory", lambda: tickets)
    monkeypatch.setattr(handoff_watch, "_visit", lambda path, now: calls.append(path.name))
    for i in range(handoff_watch._BATCH):
        (tickets / f"{i}.json").touch()
    assert pending.due(100)
    pending.visit(100)
    if pending.due(101):
        pending.visit(101)
    assert len(calls) == handoff_watch._BATCH
    assert pending.due(116)
    pending.visit(116)
    assert len(calls) == 2 * handoff_watch._BATCH
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(handoff_watch, "directory", lambda: empty)
    pending = handoff_watch.Pending()
    assert not pending.due(118)
    stat, seen = Path.stat, []
    with monkeypatch.context() as m:
        m.setattr(os, "scandir", lambda *_: pytest.fail("empty directory rescanned"))
        m.setattr(Path, "stat", lambda path, *a, **k: seen.append(path) or stat(path, *a, **k))
        assert not pending.due(200)
    assert seen == [empty]


def test_early_grant_without_a_ready_message_only_owes_a_reminder(repo, private, monkeypatch):
    monkeypatch.setattr(auto_resume_gate, "since", lambda: time.time() - 36000)
    run_id, spill = _submitted(repo, private, monkeypatch)
    real = child.start_minted

    def grant_first(*args, **kwargs):
        assert _owner_start(repo, run_id)["ok"]
        return real(*args, **kwargs)

    monkeypatch.setattr(child, "start_minted", grant_first)
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 0
    marker, folder = _paths(repo, run_id)
    assert not marker.exists()
    assert _one(folder)
    before = _notes()
    assert len(before) == 1
    _tick(monkeypatch, time.time() + 910)
    _tick(monkeypatch, time.time() + 1000)
    assert len(_notes()) == 2 and "dispatch.minted_run" in _notes()[-1]
    assert not list(folder.glob("*.json"))


def test_a_successful_fire_is_never_undone_by_failed_notice_or_ticket_cleanup(repo, ready, monkeypatch):
    from coordinator_core.ask_spool import handoff_watch

    def unavailable(*args, **kwargs):
        raise OSError("receipt disk unavailable")

    calls = _fires(monkeypatch)
    rd = ask_contract.record_dir(repo, ready)
    with monkeypatch.context() as m:
        m.setattr(handoff_watch, "_retire", unavailable)
        _tick(m, time.time() + 910)
    receipt = handoff_start.recovery(rd)
    assert receipt.get("fired") == "fixture"
    assert "fire_failed" not in receipt
    _tick(monkeypatch, time.time() + 3600)
    _lost(_owner_start(repo, ready))
    assert len(calls) == 1


def test_a_ticket_can_only_start_the_original_script(repo, ready, monkeypatch):
    from coordinator_core.ask_spool import handoff_watch

    marker, folder = _paths(repo, ready)
    marker.unlink()
    _one(folder).unlink()
    handoff_watch.remember(repo, ready, SID, time.time(), str(repo / "elsewhere" / f"{ready}.workflow.mjs"))
    assert not marker.exists()
    assert not list(folder.glob("*.json"))
