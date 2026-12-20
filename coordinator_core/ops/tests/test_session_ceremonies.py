"""Six native routes, detached admission, durable truth, and completion push."""
import json
import os
from pathlib import Path

import pytest

from coordinator_core import session_ceremonies as worker
from coordinator_core.ops import session_ceremonies as ops


@pytest.fixture(autouse=True)
def reset_retry_state(monkeypatch, tmp_path_factory):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from coordinator_core.bash_guards import _heavy_command_class as capacity
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path_factory.mktemp("settings-home")))
    monkeypatch.setattr(capacity, "_load_box_memory_host", lambda: SimpleNamespace(
        admission_file=lambda: "fixture", admission_lock=lambda path: nullcontext()))
    monkeypatch.setattr(capacity, "admit_before_spawn", lambda *a, **k: SimpleNamespace(admitted=True, reason="admitted", peak_gib=0.25))
    monkeypatch.setattr(capacity, "register_spawn", lambda *a, **k: True)
    monkeypatch.setattr(capacity, "release_spawn", lambda *a, **k: None)
    if worker._pending_scan is not None:
        worker._pending_scan.close()
    worker._pending_scan = None
    worker._pending_active.clear()
    yield
    if worker._pending_scan is not None:
        worker._pending_scan.close()
    worker._pending_scan = None
    worker._pending_active.clear()


@pytest.fixture
def ceremony_request(tmp_path):
    return {"ceremony": "pickup", "phase": "brief", "artifact_path": "state/handoffs/test.md",
            "repo_root": str(tmp_path), "session_id": "01a1b63c-040a-76f2-a9b9-929d9a0d0098", "fire": True}


@pytest.mark.parametrize("name,phase,entry,leading", [
    ("pickup", "brief", "pickup-assemble", ["brief"]),
    ("handoff", "brief", "baton-assemble", ["brief", "handoff"]),
    ("workday_start", "launch", "ceremony-run", ["workday-start", "launch"]),
    ("workday_complete", "launch", "ceremony-run", ["workday-complete", "launch"]),
    ("workstream_start", "brief", "orient-assemble", ["brief", "--cadence", "session"]),
    ("quick_wrap", "brief", "quick-wrap-assemble", ["brief"]),
])
def test_all_six_use_existing_native_implementation(ceremony_request, name, phase, entry, leading):
    ceremony_request.update(ceremony=name, phase=phase)
    target, argv = worker.native_invocation(ceremony_request)
    assert target == entry
    assert argv[:len(leading)] == leading


def test_decisions_carried_without_reinterpretation(ceremony_request):
    ceremony_request.update(phase="apply", decisions={"coast": {"disposition": "proceed"}})
    _, argv = worker.native_invocation(ceremony_request)
    assert json.loads(argv[argv.index("--decisions") + 1]) == ceremony_request["decisions"]
    assert argv[-2:] == ["--session-id", ceremony_request["session_id"]]


def test_ceremony_cannot_be_mistaken_for_done(ceremony_request, monkeypatch):
    decision = {"judgment_points": [{"id": "confirm-scope"}], "directives": [{"id": "stamp"}]}
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": json.dumps(decision), "stderr": ""})
    result = worker.perform(ceremony_request)
    assert result["state"] == "phase-done"
    assert result["ceremony_completed"] is False
    assert result["pending_actions"]["judgment_points"] == decision["judgment_points"]
    assert result["pending_actions"]["directives"] == decision["directives"]


def _native_driver_output(tmp_path, ceremony="workday_start", state="ran", phase="awaiting-finish", name="a"):
    """Stdout of a real driver launch: digest + lock holder + generated script on disk."""
    from coordinator_core.ceremony_common.run.contract import build_digest
    runs = tmp_path / f"{ceremony}-runs-{name}"
    run_id = f"20261209T0000{sum(map(ord, name)) % 100:02d}Z"
    run_dir = runs / run_id
    run_dir.mkdir(parents=True)
    digest = build_digest(ceremony=ceremony, run_id=run_id, repo_root=str(tmp_path), state=state,
                          finish_argv=["ceremony-run", "finish"], groups=[])
    (run_dir / "digest.json").write_text(json.dumps(digest), encoding="utf-8")
    (run_dir / "lock-run-id").write_text("lock-" + name, encoding="utf-8")
    (runs / "lock.json").write_text(json.dumps({
        "pid": 1, "start_epoch": 0, "session_id": "s", "run_id": "lock-" + name, "day": "2026-12-09", "phase": phase}),
        encoding="utf-8")
    script = run_dir / "workflow.mjs"
    script.write_text("export default {}", encoding="utf-8")
    return script.as_posix(), f'digest: {(run_dir / "digest.json").as_posix()}\nWorkflow({{scriptPath: "{script.as_posix()}"}})\n'


def test_workflow_tool_is_replaced_by_real_engine_fire(ceremony_request, tmp_path, monkeypatch):
    script, stdout = _native_driver_output(tmp_path)
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": stdout, "stderr": ""})
    calls = []
    monkeypatch.setattr(worker, "_fire", lambda script, req: calls.append(script) or {"fire_id": "fire-1"})
    result = worker.perform(ceremony_request)
    assert calls == [script]
    assert result["workflow_fires"] == [{"fire_id": "fire-1"}]
    assert result["ceremony_completed"] is False


def test_result_persisted_before_completion_notice(ceremony_request, tmp_path, monkeypatch):
    ceremony_request["notify_to"] = "codex-test"
    (tmp_path / "request.json").write_text(json.dumps(ceremony_request), encoding="utf-8")
    monkeypatch.setattr(worker, "perform", lambda req: {"state": "phase-done", "ceremony_completed": False})
    class Delivery:
        status = "queued"
    def route(message):
        assert json.loads((tmp_path / "result.json").read_text())["state"] == "phase-done"
        return Delivery()
    monkeypatch.setattr(worker.bridge, "route", route)
    assert worker.run(tmp_path)["notify_status"] == "queued"


def test_exception_is_durable_and_not_success(ceremony_request, tmp_path, monkeypatch):
    (tmp_path / "request.json").write_text(json.dumps(ceremony_request), encoding="utf-8")
    def fail(req):
        raise RuntimeError("native gate failed")
    monkeypatch.setattr(worker, "perform", fail)
    result = worker.run(tmp_path)
    assert result["state"] == "phase-failed"
    assert "native gate failed" in result["error"]


def test_admission_detaches_without_wait(ceremony_request, tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path / "runs")
    captured = {}
    class Child:
        import io
        stdin = io.BytesIO()
        pid = 4567
    def spawn(argv, **kwargs):
        captured.update(argv=argv, **kwargs)
        return Child()
    monkeypatch.setattr(ops.subprocess, "Popen", spawn)
    result = ops._launch("pickup", {"artifact_path": ceremony_request["artifact_path"], "session_id": ceremony_request["session_id"]}, tmp_path)
    assert result["state"] == "accepted"
    assert result["pid"] == 4567
    assert captured["argv"][1:3] == ["-P", "-m"]
    assert captured["env"]["COORDINATOR_SESSION_ID"] == ceremony_request["session_id"]
    assert (Path(result["run_dir"]) / "request.json").is_file()


@pytest.mark.parametrize("params", [{"phase": "fake"}, {"phase": "finish"}, {"command": "shell"}])
def test_invalid_request_rejected_before_spawn(params, tmp_path):
    with pytest.raises(ValueError):
        ops.build_request("workday_start", params, tmp_path)


@pytest.mark.parametrize("bad", [None, 7, [], "../escape"])
def test_result_rejects_invalid_ids(bad):
    with pytest.raises(ValueError):
        ops.result({"run_id": bad})


def test_advance_executes_only_selected_durable_directives(tmp_path, monkeypatch, ceremony_request):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    prior = tmp_path / ("a" * 32)
    prior.mkdir()
    ceremony_request.update(ceremony="workstream_start", phase="advance", prior_run_id="a" * 32,
                            directive_ids=["refresh"], decisions={"choose": {"disposition": "defer"}})
    point = {"id": "choose", "dispositions": [{"value": "defer"}]}
    directive = {"id": "refresh", "cli": "generate-repomap", "args": []}
    (prior / "request.json").write_text(json.dumps(ceremony_request), encoding="utf-8")
    (prior / "result.json").write_text(json.dumps({"decision_object": {
        "directives": [directive], "judgment_points": [point]}}), encoding="utf-8")
    calls = []
    def native(cli, argv, cwd):
        calls.append(cli)
        obj = {"directives": [directive] if calls.count("orient-assemble") == 1 else [], "judgment_points": [point]} if cli == "orient-assemble" else {}
        return {"exit_code": 0, "stdout": json.dumps(obj), "stderr": ""}
    monkeypatch.setattr(worker, "_run_entrypoint", native)
    result = worker.perform(ceremony_request)
    assert calls == ["orient-assemble", "generate-repomap", "orient-assemble"]
    assert result["decisions"] == ceremony_request["decisions"]
    assert result["ceremony_completed"] is True
    ceremony_request["directive_ids"] = ["injected-shell"]
    with pytest.raises(ValueError, match="unknown native directive"):
        worker.perform(ceremony_request)


def test_quick_wrap_requires_native_gate_and_work_finished(ceremony_request):
    ceremony_request.update(ceremony="quick_wrap", phase="advance", work_finished=True)
    result = {"exit_code": 0, "pending_actions": {"directives": [], "judgment_points": []},
              "decision_object": {"gates": {"entry_test": {"computed_failures": []},
                                            "run_close": {"verdict": "not-applicable", "outstanding": []},
                                            "commit_outcome": {"status": "empty"}}}}
    assert worker._completed(ceremony_request, result)
    ceremony_request["work_finished"] = False
    assert not worker._completed(ceremony_request, result)
    ceremony_request["work_finished"] = True
    result["decision_object"]["gates"]["run_close"]["verdict"] = "indeterminate"
    assert not worker._completed(ceremony_request, result)


def test_dead_worker_never_remains_running(tmp_path, monkeypatch):
    import psutil
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    run_dir = tmp_path / ("b" * 32)
    run_dir.mkdir()
    (run_dir / "request.json").write_text("{}")
    (run_dir / "child.json").write_text(json.dumps({"pid": 99, "birth": 12}))
    def vanished(pid):
        raise psutil.NoSuchProcess(pid)
    monkeypatch.setattr(psutil, "Process", vanished)
    assert ops.result({"run_id": "b" * 32})["state"] == "phase-failed"


def test_notification_failure_retained_for_bounded_idle_retry(tmp_path, monkeypatch, ceremony_request):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    run_dir = tmp_path / ("c" * 32)
    run_dir.mkdir()
    ceremony_request["notify_to"] = "codex-test"
    (run_dir / "request.json").write_text(json.dumps(ceremony_request))
    monkeypatch.setattr(worker, "perform", lambda req: {"state": "phase-done", "ceremony_completed": False})
    class Delivery:
        status = "refused"
    monkeypatch.setattr(worker.bridge, "route", lambda message: Delivery())
    assert worker.run(run_dir)["notify_status"] == "refused"
    marker = tmp_path / "pending-notifications" / (run_dir.name + ".json")
    assert marker.is_file()
    Delivery.status = "queued"
    worker.retry_pending_notifications()
    assert not marker.exists()
    assert json.loads((run_dir / "result.json").read_text())["notified_at"]


def test_refused_notification_does_not_starve_other_records(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    pending = tmp_path / "pending-notifications"
    pending.mkdir()
    for key in ("d", "e"):
        path = tmp_path / (key * 32)
        path.mkdir()
        (path / "result.json").write_text(json.dumps({"state": "phase-done"}))
        (pending / (path.name + ".json")).write_text(json.dumps({"run_dir": str(path), "target": key}))
    calls = []
    def notify(path, target, marker):
        calls.append(target)
        if target == "e":
            marker.unlink()
    monkeypatch.setattr(worker, "_notify", notify)
    worker.retry_pending_notifications()
    worker.retry_pending_notifications()
    assert set(calls) == {"d", "e"}


def test_transient_retry_io_error_retains_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    pending = tmp_path / "pending-notifications"
    pending.mkdir()
    marker = pending / ("f" * 32 + ".json")
    marker.write_text(json.dumps({"run_dir": str(tmp_path), "target": "codex"}))
    def fail(*args):
        raise OSError("temporary disk failure")
    monkeypatch.setattr(worker, "_notify", fail)
    assert worker.retry_pending_notifications() is True
    assert marker.exists()


@pytest.mark.parametrize("name", ["workday_start", "workday_complete"])
def test_workday_complete_requires_native_finished_receipt_and_no_failed_rows(tmp_path, monkeypatch, ceremony_request, name):
    from coordinator_core.ceremony_common.run import ledger, spec
    ceremony_request.update(ceremony=name, phase="finish", run_id="native-run")
    observed = []
    def native_path(repo, directory, run_id):
        observed.append(directory)
        return tmp_path
    monkeypatch.setattr(ledger, "run_dir", native_path)
    monkeypatch.setattr(ledger, "read", lambda native: [{"status": "ran"}])
    result = {"exit_code": 0, "pending_actions": {}}
    assert not worker._completed(ceremony_request, result)
    (tmp_path / "finished.json").write_text("{}")
    assert worker._completed(ceremony_request, result)
    assert observed[-1] == spec.load_spec(name).run_dir_name
    monkeypatch.setattr(ledger, "read", lambda native: [{"status": "failed"}])
    assert not worker._completed(ceremony_request, result)


def test_memory_hold_spawns_nothing(tmp_path, monkeypatch, ceremony_request):
    from types import SimpleNamespace
    from coordinator_core.bash_guards import _heavy_command_class as capacity
    monkeypatch.setattr(capacity, "admit_before_spawn", lambda *a, **k: SimpleNamespace(admitted=False, reason="HOLD"))
    def forbidden(*a, **k):
        raise AssertionError("no spawn on HOLD")
    monkeypatch.setattr(ops.subprocess, "Popen", forbidden)
    assert ops._launch("workstream_start", {"session_id": ceremony_request["session_id"]}, tmp_path)["state"] == "held"


def test_pending_workflow_never_counts_as_completed(ceremony_request):
    ceremony_request.update(ceremony="workstream_start", phase="advance")
    assert not worker._completed(ceremony_request, {
        "exit_code": 0, "pending_workflows": ["script.mjs"], "pending_actions": {}})


def test_failed_child_reservation_is_terminal_and_never_runs_native(tmp_path, monkeypatch, ceremony_request):
    from coordinator_core.bash_guards import _heavy_command_class as capacity
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path / "runs")
    monkeypatch.setattr(capacity, "register_spawn", lambda *a, **k: False)
    called = []
    class Child:
        pid = 4567
        def terminate(self):
            called.append("terminate")
        def wait(self, timeout):
            called.append("wait")
    monkeypatch.setattr(ops.subprocess, "Popen", lambda *a, **k: Child())
    result = ops._launch("workstream_start", {"session_id": ceremony_request["session_id"]}, tmp_path)
    assert result["state"] == "phase-failed"
    run_dir = tmp_path / "runs" / result["run_id"]
    assert (run_dir / "result.json").is_file()
    assert not (run_dir / "admitted").exists()
    assert ops.result({"run_id": result["run_id"]})["state"] == "phase-failed"
    assert called == ["terminate", "wait"]


@pytest.mark.parametrize("change", ["unresolved-judgment", "changed-target"])
def test_advance_revalidates_native_target_and_shared_judgment_gate_before_mutation(tmp_path, monkeypatch, ceremony_request, change):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    prior = tmp_path / ("a" * 32)
    prior.mkdir()
    ceremony_request.update(ceremony="workstream_start", phase="advance", prior_run_id="a" * 32, directive_ids=["repair"])
    directive = {"id": "repair", "cli": "native-repair", "args": ["original"], "depends_on": ["allow"]}
    point = {"id": "allow", "dispositions": [{"value": "yes", "resolves": ["repair"]}]}
    (prior / "request.json").write_text(json.dumps(ceremony_request))
    (prior / "result.json").write_text(json.dumps({"decision_object": {"directives": [directive], "judgment_points": [point]}}))
    if change == "changed-target":
        directive["args"] = ["different"]
        ceremony_request["decisions"] = {"allow": "yes"}
    def native(cli, argv, cwd):
        assert cli == "orient-assemble", "mutated before revalidation/gate acceptance"
        return {"exit_code": 0, "stdout": json.dumps({"directives": [directive], "judgment_points": [point]})}
    monkeypatch.setattr(worker, "_run_entrypoint", native)
    with pytest.raises(ValueError, match="unresolved judgments|changed since"):
        worker.perform(ceremony_request)


@pytest.mark.parametrize("token,expected", [(b"admitted\n", "phase-done"), (b"", "phase-failed")])
def test_startup_pipe_admission_or_eof_has_no_wall_deadline(tmp_path, monkeypatch, ceremony_request, token, expected):
    from types import SimpleNamespace
    ceremony_request["admission_key"] = "fixture"
    (tmp_path / "request.json").write_text(json.dumps(ceremony_request))
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(readline=lambda: token)))
    monkeypatch.setattr(worker.time, "monotonic", lambda: 999999999.0)
    monkeypatch.setattr(worker, "perform", lambda req: {"state": "phase-done", "exit_code": 0})
    result = worker.run(tmp_path)
    assert result["state"] == expected
    assert not (tmp_path / "admitted").exists(), "worker admission depends on pipe, not clock or marker timing"


def test_known_ended_recipient_preserves_disk_without_keepalive(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_runs", lambda: tmp_path)
    monkeypatch.setattr(worker, "_recipient_ended", lambda target: target == "ended")
    pending = tmp_path / "pending-notifications"
    pending.mkdir()
    marker = pending / ("e" * 32 + ".json")
    marker.write_text(json.dumps({"run_dir": str(tmp_path), "target": "ended"}))
    (tmp_path / "result.json").write_text(json.dumps({"state": "phase-done"}))
    monkeypatch.setattr(worker, "_notify", lambda *a: pytest.fail("sent to ended recipient"))
    assert worker.retry_pending_notifications() is False
    assert marker.exists()


@pytest.mark.parametrize("name", list(ops.CEREMONIES) + ["result"])
def test_real_cold_describe_exposes_typed_ceremony_contract(name):
    import io
    from contextlib import redirect_stdout
    from coordinator_core.invoke.__main__ import _dispatch_argv_body
    output = io.StringIO()
    with redirect_stdout(output), pytest.raises(SystemExit) as exit_:
        _dispatch_argv_body(["ceremony." + name, "--describe"], ".", allow_warm=False)
    assert exit_.value.code == 0
    result = json.loads(output.getvalue())
    schema = result["params_schema"]
    assert schema["additionalProperties"] is False
    if name == "result":
        assert schema["required"] == ["run_id"]
    else:
        assert schema["properties"]["phase"]["enum"] == list(ops.CEREMONIES[name])
        assert "notify_to" in schema["properties"]


def _register_live_grok(settings_home, name):
    import os
    import psutil
    sid = "0b1c2d3e-4f50-4a61-8b72-9c8d7e6f5a40"
    folder = Path(settings_home) / "host-sessions" / "grok"
    folder.mkdir(parents=True)
    row = {"schema_version": 1, "session_id": sid, "provider": "grok", "pid": os.getpid(),
           "start_epoch": int(psutil.Process(os.getpid()).create_time()), "cwd": str(Path(settings_home).resolve()),
           "role": "em", "name": name, "observed_at": 1.0}
    (folder / f"{sid}.json").write_text(json.dumps(row), encoding="utf-8")
    return sid


@pytest.mark.parametrize("by_name", [True, False])
def test_registered_grok_em_completion_notice_selects_grok_leg(tmp_path, monkeypatch, by_name):
    from coordinator_core.agent_pipe import bridge
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    name = "repo-grok-box-3"
    sid = _register_live_grok(tmp_path / "home", name)
    seen = []

    def grok_leg(binding, msg):
        seen.append(binding)
        return bridge.Delivery("handed-off", None, msg)

    monkeypatch.setitem(bridge._LEGS, "grok", grok_leg)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"state": "phase-done"}), encoding="utf-8")
    marker = tmp_path / "marker"
    marker.write_text("{}", encoding="utf-8")
    worker._notify_claimed(run_dir, name if by_name else sid, marker)
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert result["notify_status"] == "handed-off"
    assert "notify_error" not in result and result["notified_at"]
    assert [(b["kind"], b["id"]) for b in seen] == [("grok", sid)]


def _notice_run(tmp_path, state="phase-done"):
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps({"state": state}), encoding="utf-8")
    marker = tmp_path / "marker"
    marker.write_text("{}", encoding="utf-8")
    return run_dir, marker


def test_unchanged_delivered_notice_is_silent_after_result_write_failure(tmp_path, monkeypatch):
    from coordinator_core.agent_pipe import bridge
    sent = []
    monkeypatch.setattr(worker.bridge, "route", lambda msg: sent.append(msg.id) or bridge.Delivery("queued", None, msg))
    run_dir, marker = _notice_run(tmp_path)
    real_write = worker._write_json

    def failing_write(path, value):
        raise OSError("disk full")

    monkeypatch.setattr(worker, "_write_json", failing_write)
    with pytest.raises(OSError):
        worker._notify_claimed(run_dir, "codex-test", marker)
    monkeypatch.setattr(worker, "_write_json", real_write)
    worker._notify_claimed(run_dir, "codex-test", marker)
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert len(sent) == 1
    assert result["notify_status"] == "queued" and result["dedup"] == "already_routed" and result["notified_at"]
    assert not marker.exists()


def test_changed_ceremony_outcome_is_sent_again(tmp_path, monkeypatch):
    from coordinator_core.agent_pipe import bridge
    sent = []
    monkeypatch.setattr(worker.bridge, "route", lambda msg: sent.append(msg.id) or bridge.Delivery("queued", None, msg))
    run_dir, marker = _notice_run(tmp_path)
    worker._notify_claimed(run_dir, "codex-test", marker)
    (run_dir / "result.json").write_text(json.dumps({"state": "phase-failed"}), encoding="utf-8")
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert len(sent) == 2 and sent[0] != sent[1]


def test_refused_notice_stays_pending_and_resends_after_unpause(tmp_path, monkeypatch):
    from coordinator_core.agent_pipe import bridge
    status = ["refused"]
    sent = []

    def route(msg):
        sent.append(msg.id)
        return bridge.Delivery(status[0], "paused", msg)

    monkeypatch.setattr(worker.bridge, "route", route)
    run_dir, marker = _notice_run(tmp_path)
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert marker.exists()
    assert "notified_at" not in json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    status[0] = "queued"
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert len(sent) == 2 and not marker.exists()


def test_unregistered_grok_name_stays_unroutable(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    _register_live_grok(tmp_path / "home", "repo-grok-box-3")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"state": "phase-done"}), encoding="utf-8")
    worker._notify_claimed(run_dir, "other-grok-box-9", tmp_path / "marker")
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert result["notify_status"] == "unroutable"
    assert "notified_at" not in result


def test_result_answers_requested_run_when_newer_run_exists(tmp_path, monkeypatch):
    from coordinator_core import ipc
    runs = tmp_path / "runs"
    older, newer = "a" * 32, "b" * 32
    for rid in (older, newer):
        (runs / rid).mkdir(parents=True)
        (runs / rid / "result.json").write_text(
            json.dumps({"run_id": rid, "state": "phase-done"}), encoding="utf-8")
    os.utime(runs / older / "result.json", (1, 1))
    monkeypatch.setattr(ops, "_runs", lambda: runs)
    handler = ipc._REGISTRY["ceremony.result"]
    assert handler({"run_id": older})["run_id"] == older
    assert handler({"run_id": newer})["run_id"] == newer


def test_result_read_succeeds_when_the_read_marker_cannot_be_written(tmp_path, monkeypatch):
    from coordinator_core import ipc, session_ceremonies
    runs = tmp_path / "runs"
    rid = "a" * 32
    (runs / rid).mkdir(parents=True)
    (runs / rid / "result.json").write_text(
        json.dumps({"run_id": rid, "state": "phase-done"}), encoding="utf-8")
    monkeypatch.setattr(ops, "_runs", lambda: runs)

    def _deny(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(session_ceremonies, "write_read_marker", _deny)
    assert ipc._REGISTRY["ceremony.result"]({"run_id": rid})["run_id"] == rid


def test_persisted_result_names_its_own_run_not_the_one_perform_reports(ceremony_request, tmp_path, monkeypatch):
    (tmp_path / "request.json").write_text(json.dumps(ceremony_request), encoding="utf-8")
    monkeypatch.setattr(worker, "perform", lambda req: {"run_id": "f" * 32, "state": "phase-done", "ceremony_completed": False})
    worker.run(tmp_path)
    assert json.loads((tmp_path / "result.json").read_text())["run_id"] == tmp_path.name


def test_result_refuses_a_result_file_naming_another_run(tmp_path, monkeypatch):
    from coordinator_core import ipc
    runs = tmp_path / "runs"
    asked, other = "a" * 32, "b" * 32
    (runs / asked).mkdir(parents=True)
    (runs / asked / "result.json").write_text(
        json.dumps({"run_id": other, "state": "phase-done"}), encoding="utf-8")
    monkeypatch.setattr(ops, "_runs", lambda: runs)
    with pytest.raises(ipc.CallerFacingValidationError, match="not the requested"):
        ipc._REGISTRY["ceremony.result"]({"run_id": asked})


@pytest.mark.parametrize("result,verdict,pending", [
    ({"state": "phase-done", "ceremony_completed": False, "pending_actions": {"judgment_points": [{"id": "j1"}], "directives": []}}, "pending-judgement", 1),
    ({"state": "phase-done", "ceremony_completed": True, "pending_actions": {"judgment_points": [], "directives": []}}, "completed", 0),
    ({"state": "phase-done", "ceremony_completed": False, "pending_actions": {"judgment_points": [], "directives": [{"id": "d", "already_satisfied": True}]}}, "incomplete", 0),
    ({"state": "phase-done", "ceremony_completed": False, "pending_actions": {"judgment_points": [], "directives": [{"id": "d"}]}}, "pending-judgement", 1),
    ({"state": "awaiting-workflow", "ceremony_completed": False}, "awaiting-workflow", 0),
    ({"state": "workflow-dispatched", "ceremony_completed": False, "workflow_fires": [{}]}, "awaiting-workflow", 0),
    ({"state": "phase-done", "ceremony_completed": False, "workflow_fires": [{}]}, "awaiting-workflow", 0),
    ({"state": "phase-failed", "ceremony_completed": False}, "failed", 0),
    ({"state": "running", "ceremony_completed": False}, "running", 0),
    ({"state": "phase-done", "ceremony_completed": False, "pending_actions": {"judgment_points": [], "directives": ["bad", {"id": "d"}]}}, "pending-judgement", 1),
    ({"state": "phase-done", "ceremony_completed": False, "pending_actions": "bad"}, "incomplete", 0),
])
def test_ceremony_verdict_classes(result, verdict, pending):
    assert ops.ceremony_verdict(result) == (verdict, pending)


def _notice_text_for(tmp_path, monkeypatch, result):
    from coordinator_core.agent_pipe import bridge
    sent = []
    monkeypatch.setattr(worker.bridge, "route", lambda msg: sent.append(msg) or bridge.Delivery("queued", None, msg))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
    marker = tmp_path / "marker"
    marker.write_text("{}", encoding="utf-8")
    worker._notify_claimed(run_dir, "codex-test", marker)
    persisted = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    return str(sent[0]), persisted


def test_pending_judgement_notice_leads_with_verdict_and_persists_it(tmp_path, monkeypatch):
    text, persisted = _notice_text_for(tmp_path, monkeypatch, {
        "state": "phase-done", "ceremony_completed": False,
        "pending_actions": {"judgment_points": [{"id": "j1"}], "directives": []}})
    assert "ceremony PENDING JUDGEMENT (1 open)" in text and "COMPLETED" not in text
    assert "phase finished" not in text
    assert persisted["verdict"] == "pending-judgement"


def test_completed_notice_leads_with_completed(tmp_path, monkeypatch):
    text, persisted = _notice_text_for(tmp_path, monkeypatch, {"state": "phase-done", "ceremony_completed": True})
    assert "ceremony COMPLETED" in text and "PENDING" not in text
    assert persisted["verdict"] == "completed"


@pytest.mark.parametrize("result", [
    {"state": "awaiting-workflow", "ceremony_completed": False},
    {"state": "phase-done", "ceremony_completed": False},
])
def test_unfinished_non_pending_results_never_read_pending_or_completed(result):
    text = ops.verdict_notice_text("r" * 32, result)
    assert "PENDING JUDGEMENT" not in text and "COMPLETED" not in text
    assert ops.ceremony_verdict(result)[0] not in ("pending-judgement", "completed")


def test_non_handoff_and_failed_brief_results_carry_no_follow_up(ceremony_request, monkeypatch):
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": "{}", "stderr": ""})
    assert "follow_up" not in worker.perform(ceremony_request)
    ceremony_request.update(ceremony="handoff", phase="brief")
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 1, "stdout": "", "stderr": "x"})
    assert "follow_up" not in worker.perform(ceremony_request)


def _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, apply_output, **brief_fields):
    """perform(brief) -> follow_up -> filled decisions -> build_request -> worker.run -> ceremony.result."""
    from types import SimpleNamespace
    from coordinator_core import baton_assemble as ba

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    decision = {"judgment_points": ba._build_judgment_points("handoff"), "directives": []}
    calls = []

    def fake_entry(entrypoint, argv, repo_root):
        calls.append((entrypoint, argv))
        if "brief" in argv:
            return {"exit_code": 0, "stdout": json.dumps(decision), "stderr": ""}
        return {"exit_code": 0, "stdout": apply_output, "stderr": ""}

    fires = []
    monkeypatch.setattr(worker, "_run_entrypoint", fake_entry)
    monkeypatch.setattr(worker, "_fire", lambda script, req: fires.append(script) or {"fire_id": "f"})
    monkeypatch.setattr(worker, "_notify", lambda *a: None)
    ceremony_request.update(ceremony="handoff", phase="brief", **brief_fields)
    brief = worker.perform(ceremony_request)
    follow_up = brief["follow_up"]
    template = json.loads(Path(follow_up["decisions_from"]).read_text(encoding="utf-8"))
    filled = {}
    for point_id, row in template.items():
        assert row["disposition"].startswith("<")
        filled[point_id] = {"disposition": row["disposition"].strip("<>").split(" | ")[0]}
    return SimpleNamespace(brief=brief, follow_up=follow_up, filled=filled, calls=calls, fires=fires)


def _execute_follow_up(trip, repo_root, fire=True, filled=None):
    import uuid
    params = {**trip.follow_up["params"], "decisions": trip.filled if filled is None else filled, "fire": fire}
    request = ops.build_request("handoff", params, repo_root)
    run_dir = ops._runs() / uuid.uuid4().hex
    run_dir.mkdir(parents=True)
    (run_dir / "request.json").write_text(json.dumps(request), encoding="utf-8")
    worker.run(run_dir)
    assert trip.follow_up["then"]["op"] == "ceremony.result"
    return request, run_dir, ops.result({"run_id": run_dir.name})


def test_follow_up_shape_and_no_native_cli_fallback(ceremony_request, tmp_path, monkeypatch):
    trip = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, "{}", title="handoff title",
                                 artifact_path="state/handoffs/x.md")
    assert "apply_command" not in trip.brief
    assert "baton-assemble" not in json.dumps(trip.follow_up)
    assert trip.follow_up["op"] == "ceremony.handoff"
    assert trip.follow_up["params"]["phase"] == "apply"
    assert trip.follow_up["then"]["op"] == "ceremony.result"
    assert trip.brief["decisions_template"] == trip.follow_up["decisions_from"]
    assert Path(trip.follow_up["decisions_from"]).is_file()


def test_wrapper_drops_direct_apply_advice_line_keeps_other_stderr(ceremony_request, monkeypatch):
    stderr = ("note one\r\nbaton-assemble: decisions template: /t/d.json\n"
              "baton-assemble: apply with: baton-assemble.exe apply x\nlast no newline")
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": "{}", "stderr": stderr})
    ceremony_request.update(ceremony="handoff", phase="brief")
    result = worker.perform(ceremony_request)
    assert result["stderr"] == ("note one\r\nbaton-assemble: decisions template: /t/d.json\n"
                                "last no newline")
    assert "apply with" not in json.dumps(result)


def test_direct_cli_advisory_still_prints_apply_line(capsys):
    import coordinator_core.baton_assemble as ba
    ba._print_handoff_apply_advice({}, "state/handoffs/x.md", "t")
    assert "baton-assemble: apply with:" in capsys.readouterr().err


def test_follow_up_present_without_advice_and_omits_absent_fields(ceremony_request, monkeypatch):
    import coordinator_core.baton_assemble as ba
    monkeypatch.setattr(ba, "handoff_apply_advice", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": "{}", "stderr": ""})
    ceremony_request.update(ceremony="handoff", phase="brief")
    ceremony_request.pop("artifact_path")
    follow_up = worker.perform(ceremony_request)["follow_up"]
    assert follow_up["decisions_from"] is None
    assert "artifact_path" not in follow_up["params"] and "title" not in follow_up["params"]
    assert follow_up["params"]["session_id"] == ceremony_request["session_id"]


def test_follow_up_round_trip_complete(ceremony_request, tmp_path, monkeypatch):
    trip = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, json.dumps({"directives": []}),
                                 title="t")
    _, _, receipt = _execute_follow_up(trip, tmp_path)
    assert receipt["ceremony_completed"] is True
    assert ops.ceremony_verdict(receipt)[0] == "completed"


def test_follow_up_round_trip_pending_workflow_script(ceremony_request, tmp_path, monkeypatch):
    script, out = _native_driver_output(tmp_path)
    trip = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, out, title="t")
    _, _, held = _execute_follow_up(trip, tmp_path, fire=False)
    assert held["state"] == "awaiting-workflow"
    assert held["pending_workflows"] == [script]
    assert held["ceremony_completed"] is False
    assert ops.ceremony_verdict(held)[0] == "awaiting-workflow"
    assert trip.fires == []
    _, _, fired = _execute_follow_up(trip, tmp_path, fire=True)
    assert fired["state"] == "workflow-dispatched" and trip.fires == [script]
    assert ops.ceremony_verdict(fired)[0] == "awaiting-workflow"
    complete = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, "{}", title="t")
    _, _, done = _execute_follow_up(complete, tmp_path)
    assert ops.ceremony_verdict(done)[0] != ops.ceremony_verdict(held)[0]


def test_follow_up_material_decision_reaches_native_argv_unchanged(ceremony_request, tmp_path, monkeypatch):
    trip = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, "{}", title="t")
    point = next(iter(trip.filled))
    filled = {**trip.filled, point: {**trip.filled[point], "material": "see state/x.md: \"quoted\" é"}}
    _execute_follow_up(trip, tmp_path, filled=filled)
    argv = trip.calls[-1][1]
    assert json.loads(argv[argv.index("--decisions") + 1]) == filled


def test_follow_up_windows_path_with_spaces_is_one_argv_element(ceremony_request, tmp_path, monkeypatch):
    path, title = "state\\handoffs\\my dir\\x.md", "a title with spaces"
    trip = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, "{}", title=title, artifact_path=path)
    _execute_follow_up(trip, tmp_path)
    argv = trip.calls[-1][1]
    assert argv.count(path) == 1 and argv[argv.index("--title") + 1] == title


def test_follow_up_preserves_artifact_title_and_session_identity(ceremony_request, tmp_path, monkeypatch):
    trip = _brief_then_follow_up(ceremony_request, tmp_path, monkeypatch, "{}", title="my title",
                                 artifact_path="state/handoffs/id.md")
    request, run_dir, _ = _execute_follow_up(trip, tmp_path)
    sid = ceremony_request["session_id"]
    persisted = json.loads((run_dir / "request.json").read_text(encoding="utf-8"))
    for source in (trip.follow_up["params"], persisted):
        assert (source["artifact_path"], source["title"], source["session_id"]) == (
            "state/handoffs/id.md", "my title", sid)
    argv = trip.calls[-1][1]
    assert "state/handoffs/id.md" in argv and argv[argv.index("--title") + 1] == "my title"
    assert argv[argv.index("--session-id") + 1] == sid


def _brief_with_points(ceremony_request, monkeypatch, tmp_path, point_ids, **fields):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    decision = {"judgment_points": [
        {"id": pid, "dispositions": [{"value": "proceed"}, {"value": "hold"}]} for pid in point_ids], "directives": []}
    monkeypatch.setattr(worker, "_run_entrypoint",
                        lambda *a: {"exit_code": 0, "stdout": json.dumps(decision), "stderr": ""})
    ceremony_request.update(ceremony="handoff", phase="brief", **fields)
    return worker.perform(ceremony_request)


def test_changed_brief_in_same_session_gets_fresh_template_and_old_answers_survive(ceremony_request, tmp_path, monkeypatch):
    first = _brief_with_points(ceremony_request, monkeypatch, tmp_path, ["jp-old"], artifact_path="old.md")
    old = Path(first["follow_up"]["decisions_from"])
    old.write_text(json.dumps({"jp-old": {"disposition": "proceed"}}), encoding="utf-8")
    second = _brief_with_points(ceremony_request, monkeypatch, tmp_path, ["jp-new"], artifact_path="new.md")
    fresh = Path(second["follow_up"]["decisions_from"])
    assert fresh != old
    assert set(json.loads(fresh.read_text(encoding="utf-8"))) == {"jp-new"}
    assert json.loads(old.read_text(encoding="utf-8")) == {"jp-old": {"disposition": "proceed"}}
    assert second["decisions_template"] == str(fresh)


def test_identical_rebrief_reuses_the_filled_template(ceremony_request, tmp_path, monkeypatch):
    first = _brief_with_points(ceremony_request, monkeypatch, tmp_path, ["jp-a"], artifact_path="a.md")
    path = Path(first["follow_up"]["decisions_from"])
    path.write_text(json.dumps({"jp-a": {"disposition": "hold"}}), encoding="utf-8")
    again = _brief_with_points(ceremony_request, monkeypatch, tmp_path, ["jp-a"], artifact_path="a.md")
    assert again["follow_up"]["decisions_from"] == str(path)
    assert json.loads(path.read_text(encoding="utf-8")) == {"jp-a": {"disposition": "hold"}}
    assert "decisions_template_stale" not in again


def test_corrected_brief_with_same_artifact_and_different_judgments_does_not_reuse(ceremony_request, tmp_path, monkeypatch):
    first = _brief_with_points(ceremony_request, monkeypatch, tmp_path, ["jp-a"], artifact_path="a.md")
    old = Path(first["follow_up"]["decisions_from"])
    old.write_text(json.dumps({"jp-a": {"disposition": "hold"}}), encoding="utf-8")
    second = _brief_with_points(ceremony_request, monkeypatch, tmp_path, ["jp-a", "jp-b"], artifact_path="a.md")
    fresh = Path(second["follow_up"]["decisions_from"])
    assert fresh != old and set(json.loads(fresh.read_text(encoding="utf-8"))) == {"jp-a", "jp-b"}
    assert json.loads(old.read_text(encoding="utf-8")) == {"jp-a": {"disposition": "hold"}}
    assert second["decisions_template_stale"]["code"] == "decisions-template-stale"
    assert second["decisions_template_stale"]["fresh_path"] == str(fresh)


def test_nonzero_native_exit_with_plain_workflow_line_stays_phase_failed(ceremony_request, tmp_path, monkeypatch):
    script, stdout = _native_driver_output(tmp_path)
    ceremony_request.update(ceremony="handoff", phase="apply", fire=False, decisions={})
    monkeypatch.setattr(worker, "_fire", lambda *a: pytest.fail("fired"))
    for out in (stdout, "failed\n"):
        monkeypatch.setattr(worker, "_run_entrypoint", lambda *a, out=out: {"exit_code": 17, "stdout": out, "stderr": ""})
        result = worker.perform(ceremony_request)
        assert result["state"] == "phase-failed" and "pending_workflows" not in result
        assert result["ceremony_completed"] is False


def test_prose_only_workflow_text_is_not_pending(ceremony_request, tmp_path, monkeypatch):
    ceremony_request.update(ceremony="handoff", phase="apply", fire=False, decisions={})
    prose = 'Workflow({scriptPath: "nowhere/workflow.mjs"})\n'
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": prose, "stderr": ""})
    result = worker.perform(ceremony_request)
    assert "pending_workflows" not in result and result["state"] == "phase-done"
    script, stdout = _native_driver_output(tmp_path, phase="launching", name="b")
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": stdout, "stderr": ""})
    assert "pending_workflows" not in worker.perform(ceremony_request)


def test_driver_shaped_state_gives_awaiting_workflow(ceremony_request, tmp_path, monkeypatch):
    script, stdout = _native_driver_output(tmp_path, name="c")
    ceremony_request.update(ceremony="handoff", phase="apply", fire=False, decisions={})
    monkeypatch.setattr(worker, "_run_entrypoint", lambda *a: {"exit_code": 0, "stdout": stdout, "stderr": ""})
    result = worker.perform(ceremony_request)
    assert result["state"] == "awaiting-workflow" and result["pending_workflows"] == [script]


def _dead_worker_run(run_id, birth=1.0):
    run_dir = ops._runs() / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "request.json").write_text("{}", encoding="utf-8")
    (run_dir / "child.json").write_text(json.dumps({"pid": 2 ** 22 + 7, "birth": birth}), encoding="utf-8")
    return run_dir


def test_receipt_published_while_worker_exits_wins_over_phase_failed(monkeypatch):
    import psutil
    import uuid
    run_id = uuid.uuid4().hex
    run_dir = _dead_worker_run(run_id)
    receipt = {"run_id": run_id, "state": "phase-done", "ceremony_completed": True}

    def vanishing(pid):
        (run_dir / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(psutil, "Process", vanishing)
    assert ops.result({"run_id": run_id}) == receipt


def test_dead_worker_without_receipt_is_still_phase_failed(monkeypatch):
    import uuid
    run_id = uuid.uuid4().hex
    _dead_worker_run(run_id)
    assert ops.result({"run_id": run_id})["state"] == "phase-failed"


def test_missing_child_birth_is_indeterminate_never_running(monkeypatch):
    import psutil
    import uuid
    run_id = uuid.uuid4().hex
    _dead_worker_run(run_id, birth=None)
    monkeypatch.setattr(psutil, "Process", lambda pid: object())
    assert ops.result({"run_id": run_id})["state"] == "indeterminate"


def test_notify_never_overwrites_a_terminal_receipt_with_the_synthetic_failure(monkeypatch):
    from coordinator_core.agent_pipe import bridge
    import uuid
    run_id = uuid.uuid4().hex
    run_dir = _dead_worker_run(run_id)
    receipt = {"run_id": run_id, "state": "phase-done", "ceremony_completed": True}

    def raced(params, repo_root=None):
        (run_dir / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
        return {"run_id": run_id, "state": "phase-failed", "ceremony_completed": False}

    monkeypatch.setattr(ops, "result", raced)
    monkeypatch.setattr(worker.bridge, "route", lambda msg: bridge.Delivery("queued", None, msg))
    marker = run_dir / "marker"
    marker.write_text("{}", encoding="utf-8")
    worker._notify_claimed(run_dir, "codex-test", marker)
    persisted = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert persisted["state"] == "phase-done" and persisted["ceremony_completed"] is True


@pytest.mark.parametrize("transport", ["queued", "delivered", "handed-off"])
def test_recovery_keeps_original_transport_status_and_marks_dedup(tmp_path, monkeypatch, transport):
    from coordinator_core.agent_pipe import bridge
    sent = []
    monkeypatch.setattr(worker.bridge, "route", lambda msg: sent.append(msg.id) or bridge.Delivery(transport, None, msg))
    run_dir, marker = _notice_run(tmp_path)
    real_write = worker._write_json
    monkeypatch.setattr(worker, "_write_json", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        worker._notify_claimed(run_dir, "codex-test", marker)
    monkeypatch.setattr(worker, "_write_json", real_write)
    worker._notify_claimed(run_dir, "codex-test", marker)
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert len(sent) == 1
    assert result["notify_status"] == transport and result["dedup"] == "already_routed"
    assert not marker.exists()


def test_recovery_of_a_legacy_delivery_with_no_transport_record_is_unknown(tmp_path, monkeypatch):
    from coordinator_core.agent_pipe import bridge
    sent = []
    monkeypatch.setattr(worker.bridge, "route", lambda msg: sent.append(msg.id) or bridge.Delivery("queued", None, msg))
    run_dir, marker = _notice_run(tmp_path)
    worker._notify_claimed(run_dir, "codex-test", marker)
    (run_dir / "notify-transport.json").unlink()
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    result.pop("notified_at"), result.pop("notify_status")
    (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
    worker._notify_claimed(run_dir, "codex-test", marker)
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert len(sent) == 1 and result["notify_status"] == "unknown" and result["dedup"] == "already_routed"


def _read_marker_run(tmp_path, run_id):
    run_dir = ops._runs() / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "request.json").write_text("{}", encoding="utf-8")
    (run_dir / "result.json").write_text(json.dumps({"run_id": run_id, "state": "phase-done"}), encoding="utf-8")
    marker = tmp_path / "pending"
    marker.write_text("{}", encoding="utf-8")
    return run_dir, marker


def _routes(monkeypatch):
    """Stub the bridge route and return the list of routed message ids."""
    from coordinator_core.agent_pipe import bridge
    sent = []
    monkeypatch.setattr(worker.bridge, "route", lambda msg: sent.append(msg.id) or bridge.Delivery("queued", None, msg))
    return sent


def test_unread_result_routes_exactly_once(tmp_path, monkeypatch):
    import uuid
    sent = _routes(monkeypatch)
    run_dir, marker = _read_marker_run(tmp_path, uuid.uuid4().hex)
    worker._notify_claimed(run_dir, "codex-test", marker)
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert len(sent) == 1


def test_valid_matching_read_suppresses_the_notice(tmp_path, monkeypatch):
    import uuid
    sent = _routes(monkeypatch)
    run_id = uuid.uuid4().hex
    run_dir, marker = _read_marker_run(tmp_path, run_id)
    assert ops.result({"run_id": run_id})["state"] == "phase-done"
    assert json.loads((run_dir / "read.marker").read_text(encoding="utf-8"))["run_id"] == run_id
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert sent == [] and not marker.exists()


def test_zero_byte_read_marker_routes_the_notice(tmp_path, monkeypatch):
    import uuid
    sent = _routes(monkeypatch)
    run_dir, marker = _read_marker_run(tmp_path, uuid.uuid4().hex)
    (run_dir / "read.marker").write_bytes(b"")
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert len(sent) == 1


def test_mismatched_run_id_payload_writes_no_marker_and_notice_routes(tmp_path, monkeypatch):
    import uuid
    sent = _routes(monkeypatch)
    run_id = uuid.uuid4().hex
    run_dir, marker = _read_marker_run(tmp_path, run_id)
    (run_dir / "result.json").write_text(json.dumps({"run_id": "f" * 32, "state": "phase-done"}), encoding="utf-8")
    with pytest.raises(Exception, match="names run"):
        ops.result({"run_id": run_id})
    assert not (run_dir / "read.marker").exists()
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert len(sent) == 1


def test_read_marker_for_a_changed_generation_does_not_suppress(tmp_path, monkeypatch):
    import uuid
    sent = _routes(monkeypatch)
    run_id = uuid.uuid4().hex
    run_dir, marker = _read_marker_run(tmp_path, run_id)
    ops.result({"run_id": run_id})
    (run_dir / "result.json").write_text(json.dumps({"run_id": run_id, "state": "phase-failed"}), encoding="utf-8")
    worker._notify_claimed(run_dir, "codex-test", marker)
    assert len(sent) == 1


def _handoff_brief_stdout(scaffold):
    return json.dumps({"judgment_points": [], "directives": [],
                       "artifact": {"path": "state/handoffs/pred.md", "lineage": {"output_path": scaffold}}})


def test_handoff_brief_follow_up_pins_resolved_artifact_and_apply_replays_it(ceremony_request, tmp_path, monkeypatch):
    scaffold = tmp_path / "state" / "handoffs" / "new.md"
    scaffold.parent.mkdir(parents=True)
    scaffold.write_text("---\ntitle: PLACEHOLDER\n---\nbody\n", encoding="utf-8")
    ceremony_request.update(ceremony="handoff", phase="brief", session_id="sess-1", repo_root=str(tmp_path))
    ceremony_request.pop("artifact_path", None)
    monkeypatch.setattr(worker, "_run_entrypoint",
                        lambda *a: {"exit_code": 0, "stdout": _handoff_brief_stdout(str(scaffold)), "stderr": ""})
    brief = worker.perform(ceremony_request)
    assert brief["follow_up"]["params"]["artifact_path"] == "state/handoffs/pred.md"
    assert brief["fill_owed"] and brief["ceremony_completed"] is False

    seen = []
    monkeypatch.setattr(worker, "_run_entrypoint", lambda cli, argv, cwd: seen.append(argv) or
                        {"exit_code": 0, "stdout": _handoff_brief_stdout(str(scaffold)), "stderr": ""})
    apply_req = {**ceremony_request, "phase": "apply", "decisions": {}}
    apply_req.pop("artifact_path", None)
    result = worker.perform(apply_req)
    assert "state/handoffs/pred.md" in seen[0]
    assert result["ceremony_completed"] is False
    pin = worker._pin_file(apply_req)
    assert pin.exists()

    scaffold.write_text("---\ntitle: Real\n---\nbody\n", encoding="utf-8")
    assert worker.perform(apply_req)["ceremony_completed"] is True
    assert not pin.exists()
