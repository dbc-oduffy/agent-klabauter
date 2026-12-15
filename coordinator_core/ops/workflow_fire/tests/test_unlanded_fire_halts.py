"""A drain-style fire whose driver ends without landing its run leaves a halt record and tells the submitter."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import notice
from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run, minted_run, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import completion, fire
from coordinator_core.ops.workflow_fire.notify import refresh_record
from coordinator_core.warm import live_runs

RUN = "warp-2026-11-28-halted-cotenant-review-carries-own-hunks-423d66-20261130T203059-14afb2"
SUBMITTER = "bf33a8ed-709e-4844-b1de-4f5b3e2420bf"
DEAD_PID = 2**22 + 12345
REASON = "plan-blitz reported no ready plan"
COMMITS: list = []


@pytest.fixture(autouse=True)
def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(completion, "_next_tick", 0.0)
    monkeypatch.setattr(completion, "_active", {})
    monkeypatch.setattr(completion, "_repo_cursor", 0)
    monkeypatch.setattr(completion, "_scans", {})
    monkeypatch.setattr(completion, "_scan_stamps", {})
    from coordinator_core.agent_pipe import notice_ledger

    monkeypatch.setattr(notice_ledger, "deliver", lambda *a, **k: SimpleNamespace(status="unroutable", reason="no route"))
    COMMITS.clear()

    def commit(root, run_id, prior, reason, halted="run_failed", action=None):
        COMMITS.append((run_id, halted))
        return {"committed": True, "sha": "abc"}

    monkeypatch.setattr(failed_fire_halt, "_commit", commit)


def _stage(root: Path, stage: str = "minted", **extra) -> Path:
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    body = {"stage": stage, "last_activity_at": "2020-01-01T00:00:00Z", "submitter_session_id": SUBMITTER,
            "session_id": "7a0a9cce-19da-4784-a4f7-5483c1d7fd87", **extra}
    (rd / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")
    return rd


def _fire_record(root: Path, result: str, *, notify_to: str | None = SUBMITTER, **extra) -> tuple:
    log = root / "fires" / "logs" / "f1.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    envelope = {"type": "result", "subtype": "success", "is_error": False, "session_id": "drv", "result": result}
    log.write_text(json.dumps(envelope) + "\n", encoding="utf-8")
    path = root / "fires" / "f1.json"
    record = {"fire_id": "f1", "state": "running", "pid": DEAD_PID, "pid_birth": 1.0, "execution_started": True,
              "repo_root": str(root), "run_id": RUN, "log_path": str(log), "script_path": str(root / "s.mjs"),
              "sha256": "x", "reserved_at": 1.0, "started_at": 1.0,
              **({"notify_to": notify_to} if notify_to else {}), **extra}
    fire._write_record(path, record)
    return path, record


def _notices(root: Path) -> list:
    path = Path(notice.notice_path(str(root), SUBMITTER))
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _marker(root: Path) -> dict | None:
    return halted_run._read(record_dir(root, RUN))


def test_refusal_exit_with_minted_stage_yields_one_halt_marker_and_one_notice(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record = _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    out = refresh_record(path, record)
    assert out["state"] == "exited" and out["outcome"] == "not_landed"
    marker = _marker(tmp_path)
    assert marker["status"] == "halted" and marker["halted"] == "refusal" and REASON in marker["reason"]
    failed_fire_halt.join_commits()
    assert fire._read_record(path)["halt_commit"]["committed"] is True
    [line] = _notices(tmp_path)
    assert line["run_id"] == RUN and line["halted"] == "refusal" and REASON in line["reason"]


def test_prose_result_reason_is_recovered_and_halt_is_run_failed(tmp_path: Path) -> None:
    _stage(tmp_path)
    prose = f"The halt reason is `{REASON}`.\n\nI did not run land_run."
    path, record = _fire_record(tmp_path, prose)
    refresh_record(path, record)
    marker = _marker(tmp_path)
    assert marker["halted"] == "run_failed" and REASON in marker["reason"]


def test_unparsed_result_falls_back_to_the_outcome_basis(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record = _fire_record(tmp_path, "nothing structured")
    refresh_record(path, record)
    assert "stopped at run-stage 'minted'" in _marker(tmp_path)["reason"]


def _prior_marker(root: Path, status: str) -> None:
    rd = record_dir(root, RUN)
    if status == "halted":
        halted_run.write_halt_marker(rd, halted="parked", sizing_rel=None, reason="parked earlier")
    else:
        (rd / "halted.json").write_text(json.dumps({"status": status, "halted": "x"}), encoding="utf-8")


@pytest.mark.parametrize("status", ["halted", "landed", "superseded", "closed"])
def test_a_run_already_ended_or_closed_out_gets_no_new_record_or_notice(tmp_path: Path, status: str) -> None:
    _stage(tmp_path)
    _prior_marker(tmp_path, status)
    before = (record_dir(tmp_path, RUN) / "halted.json").read_bytes()
    path, record = _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    out = refresh_record(path, record)
    assert (record_dir(tmp_path, RUN) / "halted.json").read_bytes() == before
    assert _notices(tmp_path) == [] and out["unlanded_halt"]["runs"] == []


@pytest.mark.parametrize("holder", ["stage_wait", "live_stage", "minted_child"])
def test_a_waiting_or_live_run_gets_no_record_or_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: str) -> None:
    _stage(tmp_path)
    if holder == "stage_wait":
        monkeypatch.setattr(stage_wait, "read", lambda root, run_id: {"run_id": run_id})
    elif holder == "live_stage":
        monkeypatch.setattr(live_runs, "run_stage_live", lambda root, run_id: True)
    else:
        monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, name: False)
        monkeypatch.setattr(fire, "_chained_stamp", lambda record: None)
        monkeypatch.setattr(minted_run, "pending_chained_child", lambda root, run_id: "warp-child")
    path, record = _fire_record(tmp_path, "x")
    out = refresh_record(path, record)
    assert _marker(tmp_path) is None and _notices(tmp_path) == []
    assert out["unlanded_halt"]["runs"] == [] and out["unlanded_halt"]["skipped"]


def test_a_chained_sizing_with_a_minted_unfired_child_is_chained_and_never_halted(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.session import record_homes

    _stage(tmp_path, "sizing")
    child = "warp-2026-12-04-child-20261204T003707-435a19"
    (Path(record_homes.home_dir(str(tmp_path), "warp")) / child).mkdir(parents=True, exist_ok=True)
    cd = tmp_path / RECORD_DIR_ROOT / child
    cd.mkdir(parents=True, exist_ok=True)
    (cd / "run.json").write_text(json.dumps({"chain_parent": RUN}), encoding="utf-8")
    path, record = _fire_record(tmp_path, "x")
    out = refresh_record(path, record)
    assert out["outcome"] == "chained" and out["chained"]["child_run_id"] == child
    assert "unlanded_halt" not in out and _marker(tmp_path) is None and _notices(tmp_path) == []


def test_a_chained_sizing_with_a_dead_child_is_still_halted(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.session import record_homes

    _stage(tmp_path, "sizing")
    child = "warp-2026-12-04-child-20261204T003707-435a19"
    (Path(record_homes.home_dir(str(tmp_path), "warp")) / child).mkdir(parents=True, exist_ok=True)
    cd = tmp_path / RECORD_DIR_ROOT / child
    cd.mkdir(parents=True, exist_ok=True)
    (cd / "run.json").write_text(json.dumps({"chain_parent": RUN}), encoding="utf-8")
    (cd / "run-stage.json").write_text(json.dumps({"stage": "sizing", "staged_at": "2026-12-04T00:40:00Z"}), encoding="utf-8")
    path, record = _fire_record(tmp_path, "x")
    out = refresh_record(path, record)
    assert out["outcome"] == "not_landed" and "chained" not in out
    assert _marker(tmp_path) is not None


def test_a_landed_run_is_not_halted(tmp_path: Path) -> None:
    _stage(tmp_path, "landed")
    path, record = _fire_record(tmp_path, "x")
    out = refresh_record(path, record)
    assert out["outcome"] == "clean" and "unlanded_halt" not in out
    assert _marker(tmp_path) is None and _notices(tmp_path) == []


def test_unreadable_stage_and_no_record_dir_halts_driver_exited_unstaged(tmp_path: Path) -> None:
    path, record = _fire_record(tmp_path, "x")
    refresh_record(path, record)
    marker = _marker(tmp_path)
    assert marker["status"] == "halted" and marker["halted"] == "driver_exited_unstaged"
    assert marker["stage_reached"] == "none"


def test_a_second_refresh_writes_nothing(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record = _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    refresh_record(path, record)
    failed_fire_halt.join_commits()
    marker_bytes = (record_dir(tmp_path, RUN) / "halted.json").read_bytes()
    fire_bytes = path.read_bytes()
    refresh_record(path, fire._read_record(path))
    failed_fire_halt.join_commits()
    assert (record_dir(tmp_path, RUN) / "halted.json").read_bytes() == marker_bytes
    assert path.read_bytes() == fire_bytes
    assert len(_notices(tmp_path)) == 1 and len(COMMITS) == 1


def test_a_failed_commit_is_retried_by_the_next_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    replies = iter([{"committed": False, "error": "git busy"}, {"committed": True, "sha": "def"}])
    calls: list = []
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *a, **k: calls.append(1) or next(replies))
    _stage(tmp_path)
    path, record = _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    refresh_record(path, record)
    failed_fire_halt.join_commits()
    first = fire._read_record(path)
    assert first["halt_commit"]["committed"] is False and first["halt_commit_attempts"] == 1
    assert fire.fire_status("f1", cwd=str(tmp_path)) is not None
    failed_fire_halt.join_commits()
    second = fire._read_record(path)
    assert second["halt_commit"]["committed"] is True and second["halt_commit_attempts"] == 2
    fire.fire_status("f1", cwd=str(tmp_path))
    failed_fire_halt.join_commits()
    assert len(calls) == 2 and len(_notices(tmp_path)) == 1


def test_delivered_notice_sends_no_halt_notice_and_ended_recipient_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe import notice_ledger

    monkeypatch.setattr(notice_ledger, "deliver", lambda *a, **k: SimpleNamespace(status="delivered", reason=None))
    _stage(tmp_path)
    path, record = _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    refresh_record(path, record)
    assert _notices(tmp_path) == []
    failed_fire_halt.join_commits()
    monkeypatch.setattr(completion, "recipient_ended", lambda target: True)
    refresh_record(path, fire._read_record(path), notify=False)
    assert len(_notices(tmp_path)) == 1


def test_the_idle_tick_spawns_nothing_and_still_writes_the_marker_and_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(tmp_path)
    _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))

    def spawned(*_a, **_k):
        raise AssertionError("the tick spawned a process")

    monkeypatch.setattr(subprocess, "Popen", spawned)
    monkeypatch.setattr(subprocess, "run", spawned)
    monkeypatch.setattr(failed_fire_halt, "start_commit", lambda *a, **k: True)
    completion.on_idle_tick([tmp_path], clock=lambda: 100.0)
    assert _marker(tmp_path)["halted"] == "refusal"
    assert len(_notices(tmp_path)) == 1


def _driver() -> list:
    code = "import json;print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'d','result':'x'}))"
    return [sys.executable, "-c", code]


def _patch_fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "s.workflow.mjs"
    script.write_text("// emitted\n", encoding="utf-8")
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda script, cwd: str(tmp_path))
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda cwd: None)
    monkeypatch.setattr(fire, "build_fire_command", lambda *a, **k: _driver())
    return script


@pytest.mark.spawns_process
def test_fire_workflow_with_run_id_and_no_notify_to_notifies_the_submitter_and_halts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(tmp_path)
    script = _patch_fire(tmp_path, monkeypatch)
    out = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN, wait=True)
    assert out["notify_to"] == SUBMITTER and out["run_id"] == RUN
    assert _marker(tmp_path)["status"] == "halted"
    assert len(_notices(tmp_path)) == 1


@pytest.mark.spawns_process
def test_fire_workflow_without_a_recorded_submitter_sets_no_notify_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _stage(tmp_path)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": "pending-oracle"}), encoding="utf-8")
    script = _patch_fire(tmp_path, monkeypatch)
    out = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN, wait=True)
    assert "notify_to" not in out


@pytest.mark.spawns_process
def test_native_quota_exit_persists_a_bound_unverified_refusal(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_pauses

    _stage(tmp_path)
    script = _patch_fire(tmp_path, monkeypatch)
    envelope = {"type": "result", "is_error": True, "result": "You've hit your weekly limit"}
    monkeypatch.setattr(fire, "build_fire_command", lambda *a, **k: [
        sys.executable, "-c", "import sys; print(sys.argv[1])", json.dumps(envelope),
    ])
    launched = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN, wait=True)
    assert launched["quota_limit"]["status"] == "rejected"
    assert launched["quota_limit"]["provider"] == "claude"
    assert not launched["quota_limit"]["scope"]
    assert "quota_clear" not in launched
    assert not list(tmp_path.rglob("journal.jsonl"))
    assert halt_pauses.quota_wait(tmp_path, RUN, launched["fire_id"]).cause == "quota clearance unverified"
    assert fire.fire_status(launched["fire_id"], str(tmp_path))["quota_limit"] == launched["quota_limit"]


@pytest.mark.spawns_process
@pytest.mark.skipif(not shutil.which("node"), reason="headless workflow runtime unavailable")
@pytest.mark.parametrize("native_clear", [False, True])
def test_headless_uses_native_quota_results_instead_of_workflow_values(tmp_path, monkeypatch, native_clear):
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    path = record(tmp_path, 'try { await agent("reject", {}); } catch {} return await agent("check", {});')
    fire_id = "f" * 32
    bound = {**fire._read_record(path), "fire_id": fire_id, "run_id": RUN, "backend": "claude",
             "executor": "headless", "state": "running"}
    fire._write_record(path, bound)
    monkeypatch.setattr(headless, "_halt_failed_fire", lambda *args: None)
    _stage(tmp_path, fire_id=fire_id)

    def provider(prompt, options, *, artifact_dir, **kwargs):
        artifact_dir.mkdir(parents=True)
        native = artifact_dir / "stdout.jsonl"
        quota = {"scopeId": "account-weekly", "refusalId": "refusal-1"}
        if prompt == "reject":
            result = {"type": "result", "is_error": True, "apiErrorStatus": 429,
                      "quotaLimits": {**quota, "status": "rejected"}}
            native.write_text(json.dumps(result), encoding="utf-8")
            raise RuntimeError("provider rejected this request")
        result = {"type": "result", "is_error": False, "quotaLimits": {
            **quota, "status": "allowed", "fireId": fire_id, "repoRoot": str(tmp_path), "eventId": "clear-1",
        }}
        output = result if native_clear else {"type": "result", "is_error": False, "structured_output": result}
        native.write_text(json.dumps(output), encoding="utf-8")
        return result

    recorded = headless.execute(path, agent_runner=provider)
    saved = fire._read_record(path)
    assert saved["quota_limit"] == recorded["quota_limit"] == {
        "status": "rejected", "scope": "account-weekly", "id": "refusal-1", "provider": "claude",
        "repo_root": str(tmp_path), "fire_id": fire_id,
    }
    assert saved["state"] == "exited"
    if native_clear:
        assert saved["quota_clear"] == recorded["quota_clear"]
        assert saved["quota_clear"]["refusal_id"] == saved["quota_limit"]["id"]
    else:
        assert "quota_clear" not in saved


def test_a_commit_retry_is_paced_by_backoff_and_never_stops_at_a_count() -> None:
    from coordinator_core.ops.workflow_fire import notify

    base = {"state": "exited", "unlanded_halt": {"runs": [RUN]}, "halt_commit": {"committed": False}}
    assert notify._halt_commit_owed({**base, "halt_commit_attempts": 50}, now=1000.0) is True
    held = {**base, "halt_commit_attempts": 50, "halt_commit_not_before": 1500.0}
    assert notify._halt_commit_owed(held, now=1000.0) is False
    assert notify._halt_commit_owed(held, now=1500.0) is True


def test_failed_commits_back_off_and_the_fire_keeps_retrying_past_the_old_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import notify

    calls: list = []
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *a, **k: calls.append(1) or {"committed": False, "error": "git busy"})
    _stage(tmp_path)
    path, record = _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    refresh_record(path, record)
    failed_fire_halt.join_commits()
    for _ in range(8):
        current = fire._read_record(path)
        fire._write_record(path, {**current, "halt_commit_not_before": 0.0})
        fire.fire_status("f1", cwd=str(tmp_path))
        failed_fire_halt.join_commits()
    after = fire._read_record(path)
    assert after["halt_commit_attempts"] > 5 and len(calls) > 5
    assert after["halt_commit_not_before"] > 0.0
    assert notify._halt_commit_owed(after, now=after["halt_commit_not_before"] - 1.0) is False
    assert notify._halt_commit_owed(after, now=after["halt_commit_not_before"] + 1.0) is True


def _headless_exited(root: Path, *, outcome: str = "not_landed", exit_code=None, **extra) -> tuple:
    path = root / "fires" / "f1.json"
    record = {"fire_id": "f1", "state": "exited", "executor": "headless", "outcome": outcome, "exit_code": exit_code,
              "repo_root": str(root), "run_id": RUN, "reserved_at": 1.0, "started_at": 1.0, "sha256": "x",
              "script_path": str(root / "s.mjs"), **extra}
    fire._write_record(path, record)
    return path, record


def test_headless_staged_bound_not_landed_halts_once_with_the_staged_kind(tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire import notify

    _stage(tmp_path, "staged", fire_id="f1")
    path, record = _headless_exited(tmp_path)
    assert failed_fire_halt.staged_not_landed_refusal(tmp_path, RUN, record) is None
    out = notify._halt_unlanded(path, {**record, "state": "running"}, record)
    failed_fire_halt.join_commits()
    assert out.get("unlanded_halt", {}).get("runs") == [RUN], out.get("unlanded_halt")
    assert _marker(tmp_path)["halted"] == failed_fire_halt.HALT_DRIVER_EXITED_STAGED_NOT_LANDED
    assert out["unlanded_halt"]["runs"] == [RUN]
    assert COMMITS == [(RUN, failed_fire_halt.HALT_DRIVER_EXITED_STAGED_NOT_LANDED)]
    stage = json.loads((record_dir(tmp_path, RUN) / "run-stage.json").read_text(encoding="utf-8"))
    assert stage["stage"] == "staged"
    marker_bytes = (record_dir(tmp_path, RUN) / "halted.json").read_bytes()
    again = notify._halt_unlanded(path, fire._read_record(path), fire._read_record(path))
    failed_fire_halt.join_commits()
    assert (record_dir(tmp_path, RUN) / "halted.json").read_bytes() == marker_bytes
    assert len(COMMITS) == 1 and again["unlanded_halt"] == out["unlanded_halt"]


@pytest.mark.parametrize("case", ["failed", "exit0", "other_fire", "minted"])
def test_headless_records_not_bound_to_a_staged_not_landed_fire_keep_the_early_return(tmp_path: Path, case: str) -> None:
    from coordinator_core.ops.workflow_fire import notify

    _stage(tmp_path, "minted" if case == "minted" else "staged", fire_id="f2" if case == "other_fire" else "f1")
    kwargs = {"outcome": "failed"} if case == "failed" else {"exit_code": 0} if case == "exit0" else {}
    path, record = _headless_exited(tmp_path, **kwargs)
    assert failed_fire_halt.staged_not_landed_refusal(tmp_path, RUN, record) is not None or case == "failed"
    out = notify._halt_unlanded(path, {**record, "state": "running"}, record)
    failed_fire_halt.join_commits()
    assert "unlanded_halt" not in out and _marker(tmp_path) is None and COMMITS == []
