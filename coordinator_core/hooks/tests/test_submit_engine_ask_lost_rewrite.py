"""An unanswered Workflow submission may give its owner one start of its existing script."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from threading import Barrier
import time

import pytest

from coordinator_core import launch_records, warp_live
from coordinator_core.ask_spool import drain
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_submit_engine_ask import _payload, _repo
from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate, halted_run, run_hold, run_token, staged_stall
from coordinator_core.ops.workflow_fire import wait
from coordinator_core.session_hub_path import hub_for_common

RUN = "ask-20261225T063731-ea6379"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
ASK = "Add the widget."
SID = "11111111-2222-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


def _question(root, call="toolu_retry", session=SID):
    return _payload(root, {"ask": ASK, "source": "relayed"}, session_id=session, tool_use_id=call)


@pytest.fixture
def submission(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (root / "transcript.jsonl").write_text("", encoding="utf-8")
    calls = []

    def emit(params, cwd):
        calls.append(cwd)
        path = cwd / SCRIPT
        path.parent.mkdir(parents=True)
        path.write_text("await workflow('reader');\n", encoding="utf-8")
        rd = ask_contract.record_dir(cwd, RUN)
        rd.mkdir(parents=True)
        ask_contract.write_run_stage_at(rd, "minted", session_id=SID)
        token = run_token.mint(cwd, RUN, SCRIPT, session_id=SID, ask_sha256=hook._ask_digest(ASK))
        return {"run_id": RUN, "path": str(path), "ok": True,
                "fire_args": {"repoRoot": cwd.as_posix(), "runToken": token}}

    first = hook.evaluate(_question(root, "toolu_first"), emit=emit)["hookSpecificOutput"]
    assert first["permissionDecision"] == "allow" and "updatedInput" in first
    assert calls == [root]
    return root, first


def _repeat(root, **kwargs):
    def unexpected(*args, **extra):
        pytest.fail("a repeat emitted a new run")

    return hook.evaluate(_question(root, **kwargs), emit=unexpected)["hookSpecificOutput"]


def _same_input(original, repeated):
    assert repeated["permissionDecision"] == "allow"
    assert repeated["updatedInput"]["scriptPath"] == original["updatedInput"]["scriptPath"]
    assert bool(repeated["updatedInput"] == original["updatedInput"])
    token = original["updatedInput"]["args"]["runToken"]
    for answer in (original, repeated):
        public = json.dumps({k: v for k, v in answer.items() if k != "updatedInput"})
        assert token not in public and "escrow" not in public
        assert RUN in public


def _refused(root):
    (root / "transcript.jsonl").write_text(json.dumps({"message": {"content": [
        {"type": "tool_result", "is_error": True, "tool_use_id": "toolu_first"}
    ]}}) + "\n", encoding="utf-8")


def test_lost_first_answer_reuses_the_same_script_and_token(submission):
    root, first = submission
    prior = run_token._read_rec(root, RUN)
    assert not warp_live.runner_unproven(root, RUN)
    assert wait._unfired_run_reply(root, RUN, None, caller_sid=SID) is None
    _same_input(first, _repeat(root, call="toolu_first"))
    assert run_token._read_rec(root, RUN) == prior
    assert [r["run_id"] for r in run_token.held_records(root)] == [RUN]
    assert ask_contract.read_run_stage(root, RUN)["driver_session_ids"] == [SID]
    assert not warp_live.runner_unproven(root, RUN, now=time.time() + 901)
    assert drain.why_not_started(root, RUN, time.time() + 901, lambda: run_token.held_records(root))
    assert "updatedInput" not in _repeat(root, call="toolu_again")


def test_escrow_ends_with_token(submission):
    root, first = submission
    path = run_token._record_path(root, RUN, escrow=True)
    assert path.is_file() and not path.is_relative_to(root / "scratch")
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    assert bool(run_token.escrowed(root, RUN) == first["updatedInput"]["args"]["runToken"])
    run_token.consume(root, RUN)
    assert not path.exists()


@pytest.mark.auto_resume_live
def test_explicit_repeat_before_the_first_idle_sweep(submission, monkeypatch):
    root, first = submission
    monkeypatch.setattr(auto_resume_gate, "since", lambda: time.time() + 5)
    assert auto_resume_gate.too_old(root, RUN)
    _same_input(first, _repeat(root, call="toolu_first"))


def test_retry_after_a_refusal_joins_the_new_tool_id(submission):
    root, first = submission
    submission_path = warp_live._submission_path(root, RUN)
    before = json.loads(submission_path.read_bytes())
    _refused(root)
    _same_input(first, _repeat(root))
    sub = json.loads(submission_path.read_bytes())
    assert sub["tool_use_id"] == "toolu_retry"
    assert sub["run_base_sha"] == before["run_base_sha"]
    assert warp_live.run_for_ask(root, hook._ask_digest(ASK), session_id=SID)[0] == "live"


def test_refused_call_survives_the_preceding_nudge(submission):
    from coordinator_core.hooks import nudge_em_agent_dispatch

    root, first = submission
    _refused(root)
    nudge_em_agent_dispatch.evaluate(_question(root), env={}, repo_root=root)
    assert not run_token.is_live(root, RUN)
    _same_input(first, _repeat(root))


@pytest.mark.auto_resume_live
def test_refusal_frees_the_run_but_keeps_an_explicit_retry_at_twenty_minutes(submission, monkeypatch):
    from coordinator_core.ops.dispatch_emit import live_run_writes

    root, first = submission
    _refused(root)
    assert warp_live.live_run_for_session(root, SID) is None
    assert not run_token.held_records(root)
    assert not run_token.held_records(root, strict=True)
    assert not run_token.session_records(root, SID)
    assert not run_token.escrowed(root, RUN)
    assert RUN not in live_run_writes.live_footprints(root, exclude_run_id=None)
    retry = warp_live.WorkflowRetry(OTHER, "toolu_b", hook._ask_digest(ASK))
    assert warp_live.run_for_ask(root, retry.ask_sha256, session_id=OTHER, retry=retry) is None
    now = time.time() + 1200
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *a: False)
    drain._sweep_minted_without_dispatch(str(root), now)
    drain._sweep_stalled_launcher_children(str(root), now)
    result = drain._sweep_minted_never_launched(
        str(root), now, fire=lambda *a: pytest.fail("refused Workflow auto-fired"),
        reemit=lambda *a: pytest.fail("refused Workflow re-emitted"),
    )
    assert result["refired"] == 0
    assert ask_contract.read_run_stage(root, RUN)["stage"] == "minted"
    _same_input(first, _repeat(root))
    assert run_token.is_live(root, RUN)
    assert run_token.escrowed(root, RUN) is not None
    assert not warp_live.workflow_refused(root, RUN)


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("read_first", [False, True])
def test_refusal_bars_the_idle_sweep_and_the_halted_resume(submission, read_first, monkeypatch):
    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)
    root, _ = submission
    _refused(root)
    if read_first:
        assert warp_live.live_run_for_session(root, SID) is None
    for age in (901, 3601):
        assert drain.why_not_started(root, RUN, time.time() + age, lambda: run_token.held_records(root))
    rd = ask_contract.record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted=drain.MINTED_WITHOUT_DISPATCH, sizing_rel=None)
    assert auto_resume_gate.barred(root, RUN) == "workflow-refused"
    assert drain.why_not_started(root, RUN, time.time() + 3601, lambda: [])
    assert not ask_contract.read_run_stage(root, RUN).get("driver_session_ids")


@pytest.mark.parametrize("expired", [True, False])
def test_recovery_expires_at_session_exit_or_one_hour(submission, expired, monkeypatch):
    root, _ = submission
    _refused(root)
    assert warp_live.live_run_for_session(root, SID) is None
    now = time.time() + (3601 if expired else 1200)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *a: not expired)
    monkeypatch.setattr(time, "time", lambda: now)
    run_token.sweep_expired_escrows(root, now)
    assert not run_token._record_path(root, RUN, escrow=True).exists()
    retry = warp_live.WorkflowRetry(SID, "toolu_new", hook._ask_digest(ASK))
    assert warp_live.run_for_ask(root, retry.ask_sha256, session_id=SID, retry=retry) is None
    assert auto_resume_gate.barred(root, RUN) == "workflow-refused"


def test_halted_run_cannot_be_replayed(submission):
    root, _ = submission
    rd = ask_contract.record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None)
    retry = warp_live.WorkflowRetry(SID, "toolu_first", hook._ask_digest(ASK))
    assert not warp_live.runner_unproven(root, RUN, retry=retry)
    assert "retry" not in (warp_live.run_for_ask(root, retry.ask_sha256, session_id=SID, retry=retry) or ())
    assert not ask_contract.read_run_stage(root, RUN).get("driver_session_ids")


def test_launch_record_for_any_call_id_prevents_replay(submission, tmp_path, monkeypatch):
    root, first = submission
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: tmp_path)
    record = Path(launch_records.record_path(str(tmp_path), SID, "task"))
    record.write_text(json.dumps({"scriptPath": first["updatedInput"]["scriptPath"],
                                  "fired_at": time.time(), "tool_use_id": "toolu_other"}), encoding="utf-8")
    assert "updatedInput" not in _repeat(root)


def test_only_the_locked_recheck_can_decide(submission, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run

    root, _ = submission
    original = minted_run.start_args

    def hold_after_preparation(*args, **kwargs):
        out = original(*args, **kwargs)
        run_hold.write_hold(ask_contract.record_dir(root, RUN), run_hold.HeldRun(SID, "pm", "wait"))
        return out

    monkeypatch.setattr(minted_run, "start_args", hold_after_preparation)
    assert "updatedInput" not in _repeat(root, call="toolu_first")
    assert run_hold.blocks_launch(root, RUN)
    assert not ask_contract.read_run_stage(root, RUN).get("driver_session_ids")


def test_two_repeats_claim_only_one_launch(submission):
    root, first = submission
    _refused(root)
    ready = Barrier(2)

    def attempt(number):
        ready.wait(timeout=5)
        return _repeat(root, call=f"toolu_retry_{number}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(attempt, (1, 2)))
    assert sorted(a["permissionDecision"] for a in answers) == ["allow", "deny"]
    _same_input(first, next(a for a in answers if "updatedInput" in a))
    assert sum("updatedInput" in a for a in answers) == 1
    assert ask_contract.read_run_stage(root, RUN)["driver_session_ids"] == [SID]


def test_pending_after_the_hour_allows_a_fresh_ask(submission, monkeypatch):
    root, _ = submission
    now = time.time() + 3601
    monkeypatch.setattr(time, "time", lambda: now)
    fresh = "ask-20261225T080000-ff3322"
    calls = []

    def emit(params, cwd):
        calls.append(cwd)
        path = cwd / SCRIPT.replace(RUN, fresh)
        path.write_text("await workflow('new');\n", encoding="utf-8")
        return {"run_id": fresh, "path": str(path), "ok": True}

    answer = hook.evaluate(_question(root), emit=emit)["hookSpecificOutput"]
    assert calls == [root]
    assert fresh in answer["updatedInput"]["scriptPath"]


def test_stale_engine_does_not_mint_a_second_run(submission, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run

    root, _ = submission
    _refused(root)
    assert warp_live.live_run_for_session(root, SID) is None
    monkeypatch.setattr(minted_run, "script_emitted_under_other_engine", lambda *a: True)
    answer = _repeat(root)
    assert "updatedInput" not in answer
    reason = answer["permissionDecisionReason"]
    assert "engine was updated" in reason and "dispatch.minted_run" in reason
    assert '"action":"start"' in reason and RUN in reason
    assert not run_token.is_live(root, RUN)


@pytest.mark.parametrize("evidence", ["driver", "fire", "progress", "launch", "wait", "room"])
def test_a_start_or_wait_supersedes_the_old_refusal(submission, evidence, monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import stage_wait

    root, first = submission
    _refused(root)
    assert warp_live.live_run_for_session(root, SID) is None
    assert warp_live.workflow_refused(root, RUN)
    rd = ask_contract.record_dir(root, RUN)
    if evidence == "driver":
        ask_contract.record_driver_session_at(rd, SID)
    elif evidence == "fire":
        registry = hub_for_common(root / ".git") / "workflow-fires"
        registry.mkdir(parents=True, exist_ok=True)
        (registry / "first.json").write_text(json.dumps({
            "run_id": RUN, "fire_id": "first", "execution_started": True, "state": "exited", "exit_code": 1,
        }), encoding="utf-8")
        assert staged_stall.fire_records_for_run(root, RUN)
    elif evidence == "progress":
        monkeypatch.setattr(staged_stall, "fire_progress_epoch", lambda *a: 99.0)
    elif evidence == "launch":
        monkeypatch.setattr(warp_live, "managed_tempdir", lambda: tmp_path)
        path = Path(launch_records.record_path(str(tmp_path), SID, "after"))
        path.write_text(json.dumps({"scriptPath": first["updatedInput"]["scriptPath"],
                                    "fired_at": time.time(), "tool_use_id": "other"}), encoding="utf-8")
    elif evidence == "wait":
        assert stage_wait.park(root, RUN, ["blocking"], [], session_id=SID)
    else:
        halted_run.write_halt_marker(rd, halted="room", sizing_rel=None)
    assert not warp_live.workflow_refused(root, RUN)
    assert not auto_resume_gate.barred(root, RUN)


def test_blocker_landing_releases_waiter_with_a_nonlaunch_answer(submission, monkeypatch):
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import stage_wait

    root, _ = submission
    _refused(root)
    spooled, notices = [], []
    monkeypatch.setattr(stage_wait, "_notify_started", lambda root, record: notices.append(record["run_id"]))
    monkeypatch.setattr(spool, "spool_ask", lambda *a, **kw: spooled.append(kw.get("reason")))
    run_token.mint(root, "blocking", "scratch/warp/other.mjs")
    assert stage_wait.park(root, RUN, ["blocking"], [], session_id=SID, sizing_rel="state/sizings/x.yaml")
    run_token.consume(root, "blocking", landed={"sha": "2"*40, "rows": [], "paths": []})
    assert notices == [RUN] and spooled == []
    assert stage_wait.read(root, RUN)["resumed_by"] == "engine"
    assert run_token.escrowed(root, RUN) is not None


@pytest.mark.parametrize("cause", ["old", "landed"])
def test_an_old_or_landed_run_never_reads_the_workflow_transcript(submission, cause, monkeypatch):
    root, _ = submission
    _refused(root)
    monkeypatch.setattr(auto_resume_gate, "too_old", lambda *a: cause == "old")
    monkeypatch.setattr(auto_resume_gate, "landed", lambda *a: cause == "landed")
    monkeypatch.setattr(warp_live, "_tail", lambda *a: pytest.fail("read the transcript"))
    assert auto_resume_gate.barred(root, RUN) == (
        auto_resume_gate.OLD_CAUSE if cause == "old" else auto_resume_gate.LANDED_CAUSE
    )


def test_a_real_fire_record_prevents_replay_even_at_minted(submission):
    root, _ = submission
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "first.json").write_text(json.dumps({
        "run_id": RUN, "fire_id": "first", "execution_started": True, "state": "exited", "exit_code": 1,
    }), encoding="utf-8")
    assert staged_stall.fire_records_for_run(root, RUN)
    assert "updatedInput" not in _repeat(root, call="toolu_first")


@pytest.mark.parametrize("state", ["same-turn", "one-second-later", "missing", "unreadable"])
def test_new_call_must_see_the_first_refusal(submission, state, monkeypatch):
    root, first = submission
    path = root / "transcript.jsonl"
    if state == "one-second-later":
        now = time.time() + 1
        monkeypatch.setattr(time, "time", lambda: now)
    elif state in ("missing", "unreadable"):
        path = root / state
        if state == "unreadable":
            path.mkdir()
        sub = warp_live._submission_path(root, RUN)
        data = json.loads(sub.read_bytes())
        sub.write_text(json.dumps(dict(data, transcript_path=str(path))), encoding="utf-8")
    second = _repeat(root)
    assert sum("updatedInput" in hso for hso in (first, second)) == 1
    assert second["permissionDecision"] == "deny"
    assert "try again after the first call has ended" in second["permissionDecisionReason"]
    assert not ask_contract.read_run_stage(root, RUN).get("driver_session_ids")
    if state in ("same-turn", "one-second-later"):
        _refused(root)
        _same_input(first, _repeat(root))


@pytest.mark.parametrize("case", [
    "held", "other-owner", "transcript", "ambiguous", "stage-only", "unreadable-hold", "driver",
])
def test_no_repeat_for_other_sessions_or_evidence_of_start_or_hold(submission, case):
    root, first = submission
    rd = ask_contract.record_dir(root, RUN)
    if case == "held":
        run_hold.write_hold(rd, run_hold.HeldRun(SID, "pm", "wait"))
    elif case == "unreadable-hold":
        (rd / "held.json").write_text("{", encoding="utf-8")
    elif case == "stage-only":
        path = warp_live._submission_path(root, RUN)
        data = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(data, stage_only=True)), encoding="utf-8")
    elif case == "driver":
        ask_contract.record_driver_session_at(rd, SID)
    elif case in ("transcript", "ambiguous"):
        content = [{"type": "tool_result", "tool_use_id": "toolu_first"}]
        if case == "ambiguous":
            content.append({"type": "tool_result", "tool_use_id": "toolu_other"})
        (root / "transcript.jsonl").write_text(json.dumps({
            "message": {"content": content},
            "toolUseResult": {"status": "async_launched", "taskId": "first-task"},
        }) + "\n", encoding="utf-8")
    answer = _repeat(root, call="toolu_first", session=OTHER if case == "other-owner" else SID)
    assert "updatedInput" not in answer
    assert first["updatedInput"]["args"]["runToken"] not in json.dumps(answer)
