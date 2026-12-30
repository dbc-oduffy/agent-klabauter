"""Late writers, direct answers and claims, with the real emit and no external processes."""
import json
import time
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import contract
from coordinator_core.ask_spool import handoff_watch
from coordinator_core.ask_spool.tests.test_native_handoff_watch import _tick
from coordinator_core.hooks.tests.test_handoff_start import _lost
from coordinator_core.hooks.tests.test_native_workflow_recipient import (
    SID, _owner_start, _payload, _stop, _submitted, bind_caller_env, child,
    drain, hook, private, repo,  # noqa: F401
)
from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate, handoff_start, minted_run
from coordinator_core.session.core import session_identity_override


def _late_writer(repo, private, monkeypatch):
    run_id, spill = _submitted(repo, private, monkeypatch)
    assert "emit_pending" in _stop(SID)["reason"]
    params = json.loads(spill.read_bytes())
    params.pop("emit_kind", None)
    params["preminted_run_id"] = run_id
    with session_identity_override(SID):
        assert hook._default_emit(params, repo)["run_id"] == run_id
    return run_id, spill


@pytest.mark.parametrize("other", ["hook", "holder"])
def test_another_writer_finished_after_the_owner_got_the_notice(repo, private, monkeypatch, other):
    run_id, spill = _late_writer(repo, private, monkeypatch)
    if other == "holder":
        monkeypatch.setattr(child, "_wait_for_hook_exit", lambda *a: "exited")
        monkeypatch.setattr(minted_run, "_read_emit_record", lambda *a: {"pid": 420023})
    for _ in range(2):
        assert child.run(repo, run_id, 0, spill, workflow_session=SID,
                         emit=lambda *a: pytest.fail("already emitted"),
                         fire=lambda *a, **kw: pytest.fail("no fire")) == 0
    ready = _stop(SID, True)
    assert run_id in ready["reason"] and "dispatch.minted_run" in ready["reason"]
    assert "retry_after" not in ready["reason"] and not _stop(SID, True)
    assert handoff_watch.ticket(repo, run_id).is_file()
    assert _owner_start(repo, run_id)["ok"]
    _lost(_owner_start(repo, run_id))


@pytest.mark.parametrize("case", ["no-owner", "different", "already-starting", "held"])
def test_other_writer_does_not_invent_a_recipient_or_another_start(repo, private, monkeypatch, case):
    from coordinator_core.ops.dispatch_emit import run_hold

    run_id, spill = _late_writer(repo, private, monkeypatch)
    recipient = {"no-owner": None, "different": "other"}.get(case, SID)
    if case == "already-starting":
        assert _owner_start(repo, run_id)["ok"]
    if case == "held":
        run_hold.write_hold(ask_contract.record_dir(repo, run_id), run_hold.HeldRun("owner", "manual", "release"))
    assert child.run(repo, run_id, 0, spill, workflow_session=recipient,
                     fire=lambda *a, **kw: pytest.fail("no fire")) == 0
    assert not _stop(SID, True) and not contract.mailbox_path("other").exists()


def _overrun(repo, monkeypatch, *, lose=False, too_late=False):
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr(auto_resume_gate, "since", lambda: time.time() - 36000)
    payload = _payload(repo, "")
    payload["tool_input"]["args"] = {"ask": "Please change a.txt to read two."}
    done = []

    def spent(fn, params, root, *a, **kw):
        done.append(fn(params, root)["run_id"])
        raise hook._EmitOverran("spent just as the script landed", minted=True, run_ids=done)

    def cut_off(*args):
        raise OSError("lost hook output")

    monkeypatch.setattr(hook, "_emit_within_budget", spent)
    if lose:
        monkeypatch.setattr(hook, "_echo_named_receipt", cut_off)
    if too_late:
        monkeypatch.setattr(hook, "_direct_start", lambda *a, **kw: None)
    with bind_caller_env({}):
        reply = hook._handler(payload, repo_root=repo)["hookSpecificOutput"]
    return done[0], reply


@pytest.mark.parametrize("lost", [False, True])
def test_a_direct_rewrite_has_one_grant_even_if_the_answer_is_lost(repo, private, monkeypatch, lost):
    run_id, answer = _overrun(repo, monkeypatch, lose=lost)
    if lost:
        assert "updatedInput" not in answer
    else:
        assert answer["permissionDecision"] == "allow" and run_id in answer["updatedInput"]["scriptPath"]
    assert not private
    assert not _stop(SID)
    _lost(_owner_start(repo, run_id))
    ticket = handoff_watch.ticket(repo, run_id)
    assert ticket.exists() and json.loads(ticket.read_bytes())["notify_only"]
    _tick(monkeypatch, time.time() + 905)
    retry = _stop(SID, True)
    assert run_id in retry["reason"] and "dispatch.minted_run" in retry["reason"]
    _tick(monkeypatch, time.time() + 1800)
    assert not _stop(SID, True)


def test_a_real_launch_suppresses_the_lost_answer_reminder(repo, private, monkeypatch):
    from coordinator_core import warp_live

    run_id, answer = _overrun(repo, monkeypatch)
    script = answer["updatedInput"]["scriptPath"]
    monkeypatch.setattr(warp_live, "_launch_records", lambda session, path, dirs: [1] if session == SID and path == script else [])
    _tick(monkeypatch, time.time() + 1000)
    assert not _stop(SID)
    assert not handoff_watch.ticket(repo, run_id).exists()


def test_no_direct_input_by_the_deadline_leaves_one_ready_line_and_timer(repo, private, monkeypatch):
    run_id, reply = _overrun(repo, monkeypatch, too_late=True)
    assert "minted-notice" in reply["updatedInput"]["scriptPath"]
    assert "retry_after" in _stop(SID)["reason"]
    (args, env), = private
    assert child.run(repo, run_id, 0, Path(args[3]), workflow_session=env[child.WORKFLOW_SESSION_ENV],
                     fire=lambda *a, **kw: pytest.fail("no fire")) == 0
    assert run_id in _stop(SID, True)["reason"] and not _stop(SID, True)
    assert (ask_contract.record_dir(repo, run_id) / handoff_start.READY).exists()
    assert handoff_watch.ticket(repo, run_id).exists()


@pytest.mark.parametrize("fault", ["stage-lock", "submission", "recovery", "ticket"])
def test_failed_direct_grant_returns_a_notice_and_still_hands_off(repo, private, monkeypatch, fault):
    from coordinator_core import atomic_replace, warp_live

    grant = handoff_start.direct_grant
    write = atomic_replace.atomic_write_bytes
    injected = []

    def failed(*args, **kwargs):
        injected.append(fault)
        if fault == "stage-lock":
            raise ask_contract.RunStageLockTimeout("stage busy")
        raise OSError("write failed")

    def fail_recovery(path, *args, **kwargs):
        if path.name == handoff_start.RECOVERY:
            return failed()
        return write(path, *args, **kwargs)

    def attempt(*args, **kwargs):
        with monkeypatch.context() as m:
            if fault == "stage-lock":
                m.setattr(ask_contract, "run_stage_section", failed)
            elif fault == "submission":
                m.setattr(warp_live, "record_submission", failed)
            elif fault == "recovery":
                m.setattr(atomic_replace, "atomic_write_bytes", fail_recovery)
            else:
                m.setattr(handoff_watch, "watch_owner", failed)
            return grant(*args, **kwargs)

    monkeypatch.setattr(handoff_start, "direct_grant", attempt)
    run_id, answer = _overrun(repo, monkeypatch)
    assert injected == [fault] and not private
    assert answer["permissionDecision"] == "allow"
    assert "minted-notice" in answer["updatedInput"]["scriptPath"]
    assert run_id in answer["permissionDecisionReason"] and "dispatch.minted_run" in answer["permissionDecisionReason"]
    assert run_id in _stop(SID)["reason"] and not _stop(SID, True)
    assert (ask_contract.record_dir(repo, run_id) / handoff_start.READY).exists()
    assert not json.loads(handoff_watch.ticket(repo, run_id).read_bytes()).get("notify_only")
    assert _owner_start(repo, run_id)["ok"]
    _lost(_owner_start(repo, run_id))


@pytest.mark.parametrize("bound", [False, True])
def test_ready_delivery_without_a_writable_stage_still_excludes_a_second_start(repo, private, monkeypatch, bound):
    from coordinator_core.agent_pipe import roster

    if bound:
        roster.bind("main-session", "claude", SID)
    real_section = ask_contract.run_stage_section
    grant = handoff_start.direct_grant
    timeouts = []

    def held(rd, **kwargs):
        timeouts.append(rd)
        raise ask_contract.RunStageLockTimeout("another writer still holds the stage")

    def attempt(*args, **kwargs):
        monkeypatch.setattr(ask_contract, "run_stage_section", held)
        return grant(*args, **kwargs)

    monkeypatch.setattr(handoff_start, "direct_grant", attempt)
    run_id, answer = _overrun(repo, monkeypatch)
    assert answer["permissionDecision"] == "allow"
    assert "minted-notice" in answer["updatedInput"]["scriptPath"] and not private
    assert run_id in _stop(SID)["reason"]
    assert len(timeouts) >= 2
    assert not (ask_contract.record_dir(repo, run_id) / handoff_start.READY).exists()
    monkeypatch.setattr(ask_contract, "run_stage_section", real_section)
    assert _owner_start(repo, run_id)["ok"]
    _lost(_owner_start(repo, run_id))
