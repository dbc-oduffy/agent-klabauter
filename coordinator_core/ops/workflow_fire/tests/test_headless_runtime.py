"""Real Node runtime/broker tests; no vendor harness or model spend."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo  # noqa: F401

NODE = shutil.which("node")
RUNTIME = Path(__file__).parents[1] / "runtime.mjs"
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is required for Workflow execution")


@pytest.mark.parametrize("smoke_root", [True, False], ids=["smoke", "composed-ask"])
def test_refire_after_emitted_root_failure(repo, monkeypatch, tmp_path, smoke_root):
    from coordinator_core.hooks.submit_engine_ask import _premint_marker
    from coordinator_core.ops.dispatch_emit import ask_compose, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.deferred_emit_script import write_deferred_script
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
    from coordinator_core.ops.workflow_fire import authority, fire, headless
    from coordinator_core.ops.workflow_fire.op import _workflow_fire, _workflow_fire_status
    from coordinator_core.ops.workflow_fire.receipt import read_host_fire

    caller = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(authority, "caller_principal", lambda cwd: authority.Principal(caller, "em", {}))
    engine = tmp_path / "engine"
    stamp = engine / "coordinator_core" / "_engine_stamp"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("sha:" + "a" * 40, encoding="utf-8")
    (stamp.parent / "_engine_source_head").write_text("sha:" + "a" * 40, encoding="utf-8")
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: engine)
    monkeypatch.setattr(headless, "_executor_root", lambda: engine)
    if smoke_root:
        monkeypatch.setattr(
            ask_compose, "compose_ask_script",
            lambda **kwargs: "export const meta = {}; return await agent('Offline smoke', { label: 'smoke' });",
        )

    emit = {"ask": "Do the offline refire smoke task", "ask_source": "relayed", "session_id": caller}
    run_id = _premint_marker(emit, repo)["run_id"]
    write_halt_marker(record_dir(repo, run_id), halted="run_failed", sizing_rel=None, reason="prior attempt failed")
    launcher = write_deferred_script(repo, {**emit, "preminted_run_id": run_id})
    params = {
        "script_path": str(launcher), "expected": hashlib.sha256(launcher.read_bytes()).hexdigest(),
        "backend": "codex", "caller_session_id": caller, "run_id": run_id, "timeout_s": 10,
    }
    root = repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    receipt = root.with_name(root.name + ".emitted.json")
    reached = []
    workers = []
    bindings = []
    check_root = headless._emitted_host_root
    stage = "smoke" if smoke_root else "size"

    def observe_binding(result, record):
        live = run_token._read_rec(repo, run_id) or {}
        escrow = run_token._read_rec(repo, run_id, escrow=True) or {}
        path = (repo / result["path"]).resolve()
        bindings.append({
            "escrow_present": bool(escrow),
            "token_matches": bool(escrow and run_token.escrowed(repo, run_id)),
            "live": run_token.is_live(repo, run_id),
            "claimed": run_token._present(repo, run_id, claimed=True),
            "record_path": str((repo / live["script_path"]).resolve()) if live.get("script_path") else None,
            "emitted_path": str(path),
            "caller": record["caller_session_id"],
            "reply_digest": result["sha256"],
            "receipt_digest": json.loads(receipt.read_text(encoding="utf-8"))["sha256"],
        })
        return check_root(result, record)

    monkeypatch.setattr(headless, "_emitted_host_root", observe_binding)

    def agent(prompt, options, *, backend, fire_id, **kwargs):
        assert backend == "codex"
        assert root.is_file() and receipt.is_file()
        assert read_host_fire(repo, root) == {
            "fire_id": fire_id, "script_sha256": hashlib.sha256(root.read_bytes()).hexdigest(),
            "minted_at": run_token.minted_at(repo, run_id),
        }
        reached.append((fire_id, options["label"]))
        if len(reached) == 1:
            raise RuntimeError("injected failure after root emission")
        return {"smoke": "recovered"} if smoke_root else {"exec_status": "not_run"}

    with ThreadPoolExecutor(max_workers=1) as pool:
        class Worker:
            pid = os.getpid()

            def __init__(self, command, **kwargs):
                self.future = pool.submit(headless.execute, Path(command[-1]), agent_runner=agent)
                workers.append(self)

            def poll(self):
                return self.future.result()["exit_code"] if self.future.done() else None

        monkeypatch.setattr(headless, "_spawn_worker", Worker)

        def fire_and_wait(request):
            started = _workflow_fire(request, repo)
            assert started["executor"] == "headless" and started["backend"] == "codex"
            assert not started.get("already_fired")
            workers[-1].future.result(timeout=15)
            return _workflow_fire_status({"fire_id": started["fire_id"]}, repo)

        first = fire_and_wait(params)
        assert first["state"] == "exited" and first["outcome"] == "failed"
        assert "injected failure after root emission" in first["error"]
        assert reached == [(first["fire_id"], stage)]
        assert root.is_file() and receipt.is_file()
        digest = hashlib.sha256(root.read_bytes()).hexdigest()
        expected_binding = {
            "escrow_present": True, "token_matches": True, "live": True, "claimed": False,
            "record_path": str(root.resolve()), "emitted_path": str(root.resolve()), "caller": caller,
            "reply_digest": digest, "receipt_digest": digest,
        }
        assert bindings == [expected_binding] * 2

        second = fire_and_wait({**params, "refire": True})
        assert second["fire_id"] != first["fire_id"]
        assert bindings == [expected_binding] * 4, second.get("error")
        assert reached == [(first["fire_id"], stage), (second["fire_id"], stage)] + (
            [] if smoke_root else [(second["fire_id"], "size-retry")])
        if smoke_root:
            assert second["outcome"] == "clean", second.get("error")
            assert second["result"] == {"smoke": "recovered"}
        else:
            # The actual ask proceeds to sizing. End the offline fixture at that agent boundary.
            assert "the scout made no shell call on two asks" in second["error"]
        assert second["emitted_root"]["run_id"] == run_id
        assert fire.fire_status(first["fire_id"], cwd=str(repo))["outcome"] == "failed"

    emitted = {"path": str(root), "run_id": run_id, "sha256": digest}
    with pytest.raises(ValueError, match="caller binding mismatch"):
        check_root(emitted, {**second, "caller_session_id": "someone-else"})
    with pytest.raises(ValueError, match="script digest mismatch"):
        check_root({**emitted, "sha256": "0" * 64}, second)
    with pytest.raises(ValueError, match="run binding mismatch"):
        check_root(emitted, {**second, "run_id": "another-run"})
    other = repo / root.name
    other.write_bytes(root.read_bytes())
    other.with_name(receipt.name).write_bytes(receipt.read_bytes())
    with pytest.raises(ValueError, match="live run binding mismatch"):
        check_root({**emitted, "path": str(other)}, second)
    assert run_token.escrow(repo, run_id, "invalid")
    with pytest.raises(ValueError, match="live run binding mismatch"):
        check_root(emitted, second)


def test_refire_recovers_the_state_a_failed_refire_left(repo, monkeypatch, tmp_path):
    """The live two-receipt lifecycle: a fire fails after its emit, and the refire of that failed
    fire fails too (the state the diagnosed box held: the run record re-minted by an attempt that
    never reached its stage, the escrow consumed by it, the emitted root and receipt in place).
    The next refire must recover the run through the real fire, host runtime and dispatch.emit
    handlers. The kept node's single deterministic re-emit never observes the record and escrow
    state a failed refire leaves behind; this node drives the retry against exactly that state."""
    from coordinator_core.hooks.submit_engine_ask import _premint_marker
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.deferred_emit_script import write_deferred_script
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
    from coordinator_core.ops.workflow_fire import authority, fire, headless
    from coordinator_core.ops.workflow_fire.op import _workflow_fire, _workflow_fire_status

    caller = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(authority, "caller_principal", lambda cwd: authority.Principal(caller, "em", {}))
    engine = tmp_path / "engine"
    stamp = engine / "coordinator_core" / "_engine_stamp"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("sha:" + "a" * 40, encoding="utf-8")
    (stamp.parent / "_engine_source_head").write_text("sha:" + "a" * 40, encoding="utf-8")
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: engine)
    monkeypatch.setattr(headless, "_executor_root", lambda: engine)

    emit = {"ask": "Recover the run a failed refire left behind", "ask_source": "relayed", "session_id": caller}
    run_id = _premint_marker(emit, repo)["run_id"]
    write_halt_marker(record_dir(repo, run_id), halted="run_failed", sizing_rel=None,
                      reason="prior attempt failed")
    launcher = write_deferred_script(repo, {**emit, "preminted_run_id": run_id})
    params = {
        "script_path": str(launcher), "expected": hashlib.sha256(launcher.read_bytes()).hexdigest(),
        "backend": "codex", "caller_session_id": caller, "run_id": run_id, "timeout_s": 10,
    }
    root = repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    receipt = root.with_name(root.name + ".emitted.json")
    reached = []
    workers = []
    bindings = []
    check_root = headless._emitted_host_root

    def observe_binding(result, record):
        live = run_token._read_rec(repo, run_id) or {}
        escrow = run_token._read_rec(repo, run_id, escrow=True) or {}
        path = (repo / result["path"]).resolve()
        bindings.append({
            "escrow_present": bool(escrow),
            "record_path": str((repo / live["script_path"]).resolve()) if live.get("script_path") else None,
            "emitted_path": str(path),
            "caller": record["caller_session_id"],
            "reply_digest": result["sha256"],
            "receipt_digest": json.loads(receipt.read_text(encoding="utf-8"))["sha256"],
        })
        return check_root(result, record)

    monkeypatch.setattr(headless, "_emitted_host_root", observe_binding)

    def agent(prompt, options, *, backend, fire_id, **kwargs):
        assert backend == "codex"
        assert root.is_file() and receipt.is_file()
        reached.append((fire_id, options["label"]))
        if len(reached) <= 2:
            raise RuntimeError(f"injected failure after root emission {len(reached)}")
        return {"exec_status": "not_run"}

    with ThreadPoolExecutor(max_workers=1) as pool:
        class Worker:
            pid = os.getpid()

            def __init__(self, command, **kwargs):
                self.future = pool.submit(headless.execute, Path(command[-1]), agent_runner=agent)
                workers.append(self)

            def poll(self):
                return self.future.result()["exit_code"] if self.future.done() else None

        monkeypatch.setattr(headless, "_spawn_worker", Worker)

        def fire_and_wait(request):
            started = _workflow_fire(request, repo)
            assert started["executor"] == "headless" and started["backend"] == "codex"
            assert not started.get("already_fired")
            workers[-1].future.result(timeout=15)
            return _workflow_fire_status({"fire_id": started["fire_id"]}, repo)

        first = fire_and_wait(params)
        assert first["state"] == "exited" and first["outcome"] == "failed"
        assert "injected failure after root emission 1" in first["error"]
        assert root.is_file() and receipt.is_file()
        first_token = run_token.escrowed(repo, run_id)
        assert first_token and all(b["escrow_present"] for b in bindings)
        assert all(b["record_path"] == str(root.resolve()) for b in bindings)

        # The live two-receipt shape: the refire of the failed fire fails too, leaving the
        # run re-minted with its escrow consumed by the failed attempt.
        second = fire_and_wait({**params, "refire": True})
        assert second["fire_id"] != first["fire_id"]
        assert "injected failure after root emission 2" in second["error"]
        assert root.is_file() and receipt.is_file()
        second_token = run_token.escrowed(repo, run_id)
        assert second_token and second_token != first_token
        assert all(b["record_path"] == str(root.resolve()) for b in bindings)

        # The retry against that left-behind state recovers the run.
        third = fire_and_wait({**params, "refire": True})
        assert third["fire_id"] not in (first["fire_id"], second["fire_id"])
        assert "emitted root live run binding mismatch" not in (third.get("error") or ""), third.get("error")
        # The actual ask proceeds to sizing. End the offline fixture at that agent boundary.
        assert "the scout made no shell call on two asks" in third["error"]
        assert third["emitted_root"]["run_id"] == run_id
        assert len(reached) == 4 and reached[-1] == (third["fire_id"], "size-retry")
        assert all(b["escrow_present"] and b["record_path"] == str(root.resolve())
                   and b["emitted_path"] == str(root.resolve()) for b in bindings)
        assert all(b["reply_digest"] == b["receipt_digest"] for b in bindings)
        third_token = run_token.escrowed(repo, run_id)
        assert third_token and third_token not in (first_token, second_token)
        # Every re-mint carried the same-path prior: the failed attempts' tokens still admit.
        assert run_token.admits(repo, run_id, first_token, str(root))
        assert run_token.admits(repo, run_id, second_token, str(root))
        assert run_token.admits(repo, run_id, third_token, str(root))
        assert not run_token.admits(repo, run_id, third_token, str(root.with_name("other.workflow.mjs")))
        assert fire.fire_status(first["fire_id"], cwd=str(repo))["outcome"] == "failed"
        assert fire.fire_status(second["fire_id"], cwd=str(repo))["outcome"] == "failed"


def run_script(tmp_path, source, answer=lambda request: request["prompt"], args=None):
    script = tmp_path / "workflow.mjs"
    script.write_text(source, encoding="utf-8")
    command = [NODE, str(RUNTIME), str(script)]
    if args is not None:
        argfile = tmp_path / "args.json"
        argfile.write_text(json.dumps(args), encoding="utf-8")
        command.append(str(argfile))
    child = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    events = []
    try:
        for line in child.stdout:
            event = json.loads(line)
            events.append(event)
            if event["type"] in ("agent", "invoke"):
                child.stdin.write(json.dumps({"id": event["id"], "result": answer(event)}) + "\n")
                child.stdin.flush()
        child.wait(timeout=10)
        return child.returncode, events, child.stderr.read()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()


def test_real_broker_preserves_schema_labels_and_bound_args(tmp_path):
    code, events, stderr = run_script(tmp_path, """
/* metadata containing export const meta */
export const meta = { name: 'probe' };
const args = {value: 'bound'};
await phase('Build');
const answer = await agent(args.value, {
  label: 'builder', model: 'sonnet', agentType: 'coordinator:executor',
  schema: {type: 'object', properties: {ok: {type: 'boolean'}}}
});
console.log('diagnostic');
return {answer, untouched: 'export const meta'};
""", answer=lambda request: {"ok": True}, args={"value": "outer"})
    assert code == 0, events
    request = next(event for event in events if event["type"] == "agent")
    assert request["prompt"] == "bound"
    assert request["options"] == {
        "label": "builder", "phase": "Build", "model": "sonnet", "agentType": "coordinator:executor",
        "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
    }
    assert events[-1] == {"type": "result", "result": {"answer": {"ok": True}, "untouched": "export const meta"}}
    assert "diagnostic" in stderr


def test_pipeline_has_no_cross_item_stage_barrier(tmp_path):
    # Record scheduling: both first agents are dispatched before a reply, then
    # each item reaches its next stage without waiting for the sibling stage.
    code, events, _ = run_script(tmp_path, """export const meta = {name: 'pipeline'};
return await pipeline([1, 2],
  n => agent(String(n), {label: 'first-' + n}),
  n => agent(n + '-next', {label: 'second-' + n}));
""")
    assert code == 0, events
    prompts = [event["prompt"] for event in events if event["type"] == "agent"]
    assert prompts[:2] == ["1", "2"]
    assert events[-1]["result"] == ["1-next", "2-next"]


def test_parallel_accepts_thunks_and_promises_and_global_args(tmp_path):
    code, events, _ = run_script(tmp_path, """export const meta = {name: 'parallel'};
return await parallel([() => agent(args.value), agent('second')]);
""", args={"value": "injected"})
    assert code == 0
    assert events[-1]["result"] == ["injected", "second"]


@pytest.mark.parametrize("source, expected", [
    ("return 'export const meta = {}';", "must begin with export const meta"),
    ("export const meta = {};\nreturn brokenName;", "ReferenceError"),
    ("export const meta = {};\nawait agent(42);", "prompt must be a string"),
    ("/* broken", "Unterminated"),
])
def test_runtime_errors_are_terminal_failures(tmp_path, source, expected):
    code, events, _ = run_script(tmp_path, source)
    assert code == 1
    assert events[-1]["type"] == "error"
    assert expected in events[-1]["error"]


def test_broker_error_propagates_without_success(tmp_path):
    script = tmp_path / "fail.mjs"
    script.write_text("export const meta = {}; return await agent('fail');", encoding="utf-8")
    child = subprocess.Popen([NODE, str(RUNTIME), str(script)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    events = []
    try:
        for line in child.stdout:
            event = json.loads(line)
            events.append(event)
            if event["type"] == "agent":
                child.stdin.write(json.dumps({"id": event["id"], "error": "backend refused"}) + "\n")
                child.stdin.flush()
        assert child.wait(timeout=10) == 1
        assert events[-1]["type"] == "error"
        assert "backend refused" in events[-1]["error"]
        assert not any(event["type"] == "result" for event in events)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()


def test_nested_workflow_shares_broker_and_returns_digest(tmp_path):
    nested = tmp_path / 'nested.mjs'
    nested.write_text("""export const meta = {name: 'nested'};
phase('Nested'); log('running', args.value); await sleep(1);
return {next_action: {op: 'dispatch.land_run'}, answer: await agent(args.value)};
""", encoding='utf-8')
    code, events, _ = run_script(tmp_path, "export const meta = {}; return await workflow(" +
                                 json.dumps({'scriptPath': str(nested), 'args': {'value': 'nested'}}) + ");")
    assert code == 0, events
    assert events[-1]['result'] == {'next_action': {'op': 'dispatch.land_run'}, 'answer': 'nested'}
    assert any(event.get('event') == 'workflow-start' for event in events)
    assert any(event.get('event') == 'log' and event['message'] == 'running nested' for event in events)


@pytest.mark.parametrize(("options_args", "expected"), [
    ({}, True),
    ({"args": {"batch_count": 1}}, True),
    ({"args": {"batch_count": 2}}, False),
])
def test_nested_workflow_positional_launch_args(tmp_path, options_args, expected):
    nested = tmp_path / "nested.mjs"
    nested.write_text("export const meta = {}; return args;", encoding="utf-8")
    options = json.dumps({"scriptPath": str(nested), **options_args})
    source = f'export const meta = {{}}; const ARGS = {{"batch_count":1}}; return await workflow({options}, ARGS);'
    code, events, _ = run_script(tmp_path, source)
    if expected:
        assert code == 0 and events[-1]["result"] == {"batch_count": 1}
    else:
        assert code != 0 and "positional args disagree" in str(events[-1])


def test_recursive_workflow_fails_at_depth_bound(tmp_path):
    # run_script writes workflow.mjs; point recursion there to use exactly one
    # script and prove the guard rather than a missing-file failure.
    source = "export const meta = {}; return await workflow(" + json.dumps({'scriptPath': str(tmp_path / 'workflow.mjs')}) + ");"
    code, events, _ = run_script(tmp_path, source)
    assert code == 1
    assert 'nesting exceeds 32' in events[-1]['error']


def test_broker_eof_before_delayed_agent_is_a_terminal_error(tmp_path):
    script = tmp_path / 'eof.mjs'
    script.write_text("export const meta = {}; await sleep(20); return await agent('late');", encoding='utf-8')
    child = subprocess.run([NODE, str(RUNTIME), str(script)], input='', capture_output=True,
                           text=True, timeout=10,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert child.returncode == 1
    events = [json.loads(line) for line in child.stdout.splitlines()]
    assert events[-1]['type'] == 'error'
    assert 'closed stdin' in events[-1]['error']


def test_engine_op_uses_same_broker_response_protocol(tmp_path):
    params = {'ask': 'literal $() "quotes"', 'repo': 'C:\\dev\\project'}
    source = "export const meta = {}; return await engineOp('dispatch.emit', " + json.dumps(params) + ");"
    code, events, _ = run_script(tmp_path, source, answer=lambda request: {'run_id': 'native', 'path': 'run.mjs'})
    assert code == 0, events
    requests = [event for event in events if event['type'] == 'invoke']
    assert len(requests) == 1
    assert requests[0]['op'] == 'dispatch.emit'
    assert requests[0]['params'] == params
    assert events[-1]['result'] == {'run_id': 'native', 'path': 'run.mjs'}
    assert not any(event['type'] == 'agent' for event in events)


def test_engine_op_callback_is_shared_with_nested_workflow(tmp_path):
    nested = tmp_path / 'nested-native.mjs'
    nested.write_text("export const meta={}; return await engineOp('probe.read', args);", encoding='utf-8')
    source = "export const meta={}; return await workflow(" + json.dumps({
        'scriptPath': str(nested), 'args': {'value': 42}}) + ");"
    code, events, _ = run_script(tmp_path, source, answer=lambda request: request['params'])
    assert code == 0, events
    assert events[-1]['result'] == {'value': 42}
    assert len([event for event in events if event['type'] == 'invoke']) == 1


def test_execute_workflow_uses_supplied_engine_op_callback(tmp_path):
    module = tmp_path / 'callback.mjs'
    module.write_text("import {executeWorkflow} from " + json.dumps(RUNTIME.as_uri()) + ";\n" + """
const result = await executeWorkflow(
  "export const meta={}; return await engineOp('probe.read', {value: 7});",
  () => {throw new Error('agent must not be used')}, () => {}, {},
  {engineOp: async (op, params) => ({op, ...params})});
console.log(JSON.stringify(result));
""", encoding='utf-8')
    result = subprocess.run([NODE, str(module)], capture_output=True, text=True, timeout=10,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'op': 'probe.read', 'value': 7}


@pytest.mark.parametrize('call', ["engineOp('', {})", "engineOp('probe.read', [])"])
def test_engine_op_bad_request_is_refused_before_broker(tmp_path, call):
    code, events, _ = run_script(tmp_path, 'export const meta={}; return await ' + call + ';')
    assert code == 1
    assert not any(event['type'] == 'invoke' for event in events)


def test_engine_op_direct_run_capability_excludes_nested_workflows(tmp_path):
    nested = tmp_path / "nested-verify.mjs"
    nested.write_text("export const meta = {}; return engineOp.directRun;", encoding="utf-8")
    options = json.dumps({"scriptPath": str(nested)})
    code, events, stderr = run_script(
        tmp_path, "export const meta = {}; return [engineOp.directRun, await workflow(" + options + ")];",
    )
    assert code == 0, stderr
    assert events[-1]["result"] == [True, False]


def test_attested_staged_twin_gets_direct_run_without_host_gate(tmp_path):
    grandchild = tmp_path / "grandchild.mjs"
    grandchild.write_text(
        "export const meta = {}; return {directRun: engineOp.directRun, hostGateOwned: engineOp.hostGateOwned};",
        encoding="utf-8",
    )
    twin = tmp_path / "ask-run.staged-twin.workflow.mjs"
    twin.write_text(
        "export const meta = {};\n"
        "const denied = {};\n"
        "for (const op of ['gate.host_run', 'gate.host_receipt', 'workflow.host_start']) {\n"
        "  try { await engineOp(op, {}); denied[op] = 'allowed'; }\n"
        "  catch (err) { denied[op] = err.message; }\n"
        "}\n"
        f"const nested = await workflow({json.dumps({'scriptPath': str(grandchild)})});\n"
        "return {\n"
        "  directRun: engineOp.directRun,\n"
        "  stagedLateRows: engineOp.stagedLateRows === true,\n"
        "  hostGateOwned: engineOp.hostGateOwned,\n"
        "  denied,\n"
        "  nested,\n"
        "};\n",
        encoding="utf-8",
    )
    twin_sha = hashlib.sha256(twin.read_bytes()).hexdigest()
    root_source = (
        "export const meta = {};\n"
        "await engineOp('gate.host_run', {});\n"
        f"return await workflow({json.dumps({'scriptPath': str(twin)})});\n"
    )
    code, events, stderr = run_script(
        tmp_path,
        root_source,
        answer=lambda req: {"stage_reply": {"twin_path": str(twin), "twin_sha256": twin_sha}},
    )
    assert code == 0, (events, stderr)
    assert events[-1]["result"] == {
        "directRun": True,
        "stagedLateRows": True,
        "hostGateOwned": False,
        "denied": {
            "gate.host_run": "Nested workflows do not own host operations",
            "gate.host_receipt": "Nested workflows do not own host operations",
            "workflow.host_start": "Nested workflows do not own host operations",
        },
        "nested": {"directRun": False, "hostGateOwned": False},
    }

    cli = subprocess.run(
        [NODE, str(RUNTIME), str(twin), "--staged-sha", twin_sha],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert cli.returncode == 0, cli.stderr
    cli_events = [json.loads(line) for line in cli.stdout.splitlines()]
    assert cli_events[-1]["result"]["directRun"] is True
    assert cli_events[-1]["result"]["stagedLateRows"] is True
    assert cli_events[-1]["result"]["hostGateOwned"] is False


def test_digest_mismatched_depth_one_script_does_not_get_direct_run(tmp_path):
    twin = tmp_path / "mismatched.staged-twin.workflow.mjs"
    twin_source = (
        "export const meta = {};\n"
        "const denied = {};\n"
        "for (const op of ['gate.host_run', 'gate.host_receipt', 'workflow.host_start']) {\n"
        "  try { await engineOp(op, {}); denied[op] = 'allowed'; }\n"
        "  catch (err) { denied[op] = err.message; }\n"
        "}\n"
        "return {\n"
        "  directRun: engineOp.directRun,\n"
        "  stagedLateRows: engineOp.stagedLateRows === true,\n"
        "  hostGateOwned: engineOp.hostGateOwned,\n"
        "  denied,\n"
        "};\n"
    )
    twin.write_text(twin_source, encoding="utf-8")
    wrong_sha = "0" * 64
    probe = tmp_path / "probe-mismatch.mjs"
    probe.write_text(
        f"import {{executeWorkflow}} from {json.dumps(RUNTIME.as_uri())};\n"
        f"const source = {json.dumps(twin_source)};\n"
        f"const scriptPath = {json.dumps(str(twin))};\n"
        f"const stagedDigests = new Map([[scriptPath, {json.dumps(wrong_sha)}]]);\n"
        "const result = await executeWorkflow(\n"
        "  source,\n"
        "  () => { throw new Error('agent must not be used'); },\n"
        "  () => {},\n"
        "  {},\n"
        "  { depth: 1, scriptPath, stagedDigests, hostGateOwned: true, engineOp: async () => ({}) }\n"
        ");\n"
        "console.log(JSON.stringify(result));\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [NODE, str(probe)],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {
        "directRun": False,
        "stagedLateRows": False,
        "hostGateOwned": False,
        "denied": {
            "gate.host_run": "Nested workflows do not own host operations",
            "gate.host_receipt": "Nested workflows do not own host operations",
            "workflow.host_start": "Nested workflows do not own host operations",
        },
    }

    cli = subprocess.run(
        [NODE, str(RUNTIME), str(twin), "--staged-sha", wrong_sha],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert cli.returncode == 1
    cli_events = [json.loads(line) for line in cli.stdout.splitlines()]
    assert cli_events[-1]["type"] == "error"
    assert "Staged workflow differs from host-issued source" in cli_events[-1]["error"]


def test_policy_denial_reaches_error_event_verbatim_and_typed(tmp_path):
    script = tmp_path / "deny.mjs"
    script.write_text("export const meta = {}; return await agent('x');", encoding="utf-8")
    denial = {"tool": "Execute", "command": "sizing-assemble.exe --help", "decision": "was not run"}
    code, events, _ = run_script_reply(tmp_path, script, {"error": "AgentPolicyDenied: policy denial", "denial": denial})
    assert code == 1
    assert events[-1]["kind"] == "policy_denial" and events[-1]["denial"] == denial
    assert events[-1]["error"].startswith("AgentPolicyDenied:")


def test_plain_agent_failure_is_not_typed_as_policy_denial(tmp_path):
    script = tmp_path / "fail2.mjs"
    script.write_text("export const meta = {}; return await agent('x');", encoding="utf-8")
    code, events, _ = run_script_reply(tmp_path, script, {"error": "AgentFailed: crashed"})
    assert code == 1 and "kind" not in events[-1] and "denial" not in events[-1]


def run_script_reply(tmp_path, script, reply):
    child = subprocess.Popen([NODE, str(RUNTIME), str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    events = []
    try:
        for line in child.stdout:
            event = json.loads(line)
            events.append(event)
            if event["type"] == "agent":
                child.stdin.write(json.dumps({"id": event["id"], **reply}) + "\n")
                child.stdin.flush()
        return child.wait(timeout=10), events, child.stderr.read()
    finally:
        if child.poll() is None:
            child.kill()


def test_agent_request_identifies_executing_workflow_at_each_depth(tmp_path):
    import hashlib

    child = tmp_path / "staged.workflow.mjs"
    child_source = """export const meta = {};
return await agent('same prompt', {label:'commit'});"""
    child.write_bytes(child_source.encode())
    source = """export const meta = {};
await agent('same prompt', {label:'commit'});
return await workflow({scriptPath:args.child});"""
    rc, events, _ = run_script(tmp_path, source, args={"child": str(child)})
    assert rc == 0
    requests = [event for event in events if event["type"] == "agent"]
    assert len(requests) == 2
    for depth, (request, path) in enumerate(zip(requests, [tmp_path / "workflow.mjs", child])):
        assert request["binding"] == {
            "depth": depth, "script_path": str(path),
            "script_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }


def _headless_record(tmp_path: Path, script_text: str, *, run_id: str = "ask-20261206T000000-abcdef",
                     extra: dict | None = None) -> tuple[Path, Path]:
    source = tmp_path / "run.mjs"
    source.write_text(
        script_text if script_text.startswith("export") else "export const meta = {};\n" + script_text,
        encoding="utf-8",
    )
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    (artifacts / "start").touch()
    record_data = {
        "fire_id": "test-fire",
        "run_id": run_id,
        "script_path": str(source),
        "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "repo_root": str(tmp_path),
        "artifact_dir": str(artifacts),
        "backend": "codex",
        "journal_path": str(artifacts / "journal.jsonl"),
        "timeout_s": 10,
    }
    if extra:
        record_data.update(extra)
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps(record_data), encoding="utf-8")
    return record_path, source


def test_direct_run_unrestricted_flag_across_root_twin_nested_and_restrictions(tmp_path, monkeypatch):
    grandchild = tmp_path / "grandchild.mjs"
    grandchild.write_text("export const meta = {}; return engineOp.directRunUnrestricted;", encoding="utf-8")
    twin = tmp_path / "twin.staged-twin.workflow.mjs"
    twin.write_text(
        "export const meta = {};\n"
        f"const nested = await workflow({json.dumps({'scriptPath': str(grandchild)})});\n"
        "return { twin: engineOp.directRunUnrestricted, nested };\n",
        encoding="utf-8",
    )
    twin_sha = hashlib.sha256(twin.read_bytes()).hexdigest()
    root_source = (
        "export const meta = {};\n"
        "await engineOp('gate.host_run', {});\n"
        f"const staged = await workflow({json.dumps({'scriptPath': str(twin)})});\n"
        "return { root: engineOp.directRunUnrestricted, staged };\n"
    )
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)
    code, events, stderr = run_script(
        tmp_path,
        root_source,
        answer=lambda req: {"stage_reply": {"twin_path": str(twin), "twin_sha256": twin_sha}},
    )
    assert code == 0, (events, stderr)
    assert events[-1]["result"] == {"root": True, "staged": {"twin": True, "nested": False}}

    # Restricted by COORDINATOR_CODEX_WORKER_POLICY_FILE
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(tmp_path / "policy.json"))
    code_policy, events_policy, stderr_policy = run_script(
        tmp_path,
        root_source,
        answer=lambda req: {"stage_reply": {"twin_path": str(twin), "twin_sha256": twin_sha}},
    )
    assert code_policy == 0, (events_policy, stderr_policy)
    assert events_policy[-1]["result"] == {"root": False, "staged": {"twin": False, "nested": False}}
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)

    # Restricted by --private-cli on CLI and context.privateCli in executeWorkflow (including hostWorkflow)
    cli_script = tmp_path / "cli-private.mjs"
    cli_script.write_text(
        f"export const meta = {{}}; return {{ flag: engineOp.directRunUnrestricted, nested: await workflow({json.dumps({'scriptPath': str(grandchild)})}) }};",
        encoding="utf-8",
    )
    cli = subprocess.run(
        [NODE, str(RUNTIME), str(cli_script), "--private-cli"],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert cli.returncode == 0, cli.stderr
    cli_events = [json.loads(line) for line in cli.stdout.splitlines()]
    assert cli_events[-1]["result"] == {"flag": False, "nested": False}

    probe = tmp_path / "probe-private-ctx.mjs"
    probe.write_text(
        f"import {{executeWorkflow}} from {json.dumps(RUNTIME.as_uri())};\n"
        "const rootSrc = 'export const meta = {}; const h = await engineOp.hostWorkflow(\"emitted.mjs\"); return { root: engineOp.directRunUnrestricted, h };';\n"
        "const emittedSrc = 'export const meta = {}; return engineOp.directRunUnrestricted;';\n"
        "const result = await executeWorkflow(\n"
        "  rootSrc,\n"
        "  () => { throw new Error('agent must not be used'); },\n"
        "  () => {},\n"
        "  {},\n"
        "  {\n"
        "    depth: 0,\n"
        "    hostWorkflow: true,\n"
        "    privateCli: true,\n"
        "    engineOp: async (op) => {\n"
        "      if (op === 'workflow.host_start') {\n"
        "        const { createHash } = await import('node:crypto');\n"
        "        return { source: emittedSrc, script_path: 'emitted.mjs', script_sha256: createHash('sha256').update(emittedSrc).digest('hex'), args: {} };\n"
        "      }\n"
        "      return {};\n"
        "    },\n"
        "  }\n"
        ");\n"
        "console.log(JSON.stringify(result));\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [NODE, str(probe)],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {"root": False, "h": False}


def test_headless_verify_host_overlay_unrestricted_and_restricted(tmp_path, monkeypatch):
    import sys
    from coordinator_core.ops.dispatch_emit.engine_command import OVERLAY_VERIFY_MODULE
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.win_portability import no_console_creationflags

    run_id = "ask-20261206T000001-abcdef"
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)

    recorded_calls = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and OVERLAY_VERIFY_MODULE in cmd:
            recorded_calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout="\noverlay verdict: green\n\n", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(headless.subprocess, "run", fake_run)

    record_path, _ = _headless_record(
        tmp_path,
        f"const res = await engineOp('verify.host_overlay', {{ run_id: {json.dumps(run_id)}, repo_root: {json.dumps(str(tmp_path))} }});\nreturn res;",
        run_id=run_id,
    )
    outcome = headless.execute(record_path, terminal_runner=lambda *a: None)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert outcome["result"] == {"exit_code": 0, "detail": "overlay verdict: green"}
    assert len(recorded_calls) == 1
    cmd, kwargs = recorded_calls[0]
    assert cmd == [sys.executable, "-P", "-m", OVERLAY_VERIFY_MODULE, "--run-id", run_id, "--repo-root", str(tmp_path.resolve())]
    assert kwargs["env"]["PYTHONPATH"] == str(headless._executor_root())
    expected_no_console = no_console_creationflags()
    for k, v in expected_no_console.items():
        assert kwargs[k] == v
    if not expected_no_console:
        assert "creationflags" not in kwargs
    assert kwargs["timeout"] > 0

    # Wrong run_id is refused
    (tmp_path / "bad_run").mkdir()
    bad_run_record, _ = _headless_record(
        tmp_path / "bad_run",
        "return await engineOp('verify.host_overlay', { run_id: 'ask-20261206T000001-999999', repo_root: '.' });",
        run_id=run_id,
    )
    bad_outcome = headless.execute(bad_run_record, terminal_runner=lambda *a: None)
    assert bad_outcome["exit_code"] == 1
    assert "verify.host_overlay run_id differs" in bad_outcome["error"]

    # Policy file env refuses verify.host_overlay
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(tmp_path / "policy.json"))
    (tmp_path / "policy_run").mkdir()
    policy_record, _ = _headless_record(
        tmp_path / "policy_run",
        f"return await engineOp('verify.host_overlay', {{ run_id: {json.dumps(run_id)}, repo_root: '.' }});",
        run_id=run_id,
    )
    policy_outcome = headless.execute(policy_record, terminal_runner=lambda *a: None)
    assert policy_outcome["exit_code"] == 1
    assert "verify.host_overlay requires unrestricted host execution" in policy_outcome["error"]
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)

    # Private engine refuses verify.host_overlay and sets directRunUnrestricted to False
    class FakePrivate:
        def __init__(self, *a, **kw):
            self.roster = {}
            self.private_bin = tmp_path / "pbin"
            self.bindings_path = tmp_path / "pbind.json"
            self.allowed_cli = []

        def resource_plan(self):
            return {}

        def start(self, timeout_s):
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr(headless, "validate_private_engine_config", lambda value, backend="codex": value)
    (tmp_path / "priv_run").mkdir()
    priv_record, priv_script = _headless_record(
        tmp_path / "priv_run",
        f"const flag = engineOp.directRunUnrestricted;\ntry {{ await engineOp('verify.host_overlay', {{ run_id: {json.dumps(run_id)} }}); return {{ flag, denial: null }}; }} catch (e) {{ return {{ flag, denial: e.message }}; }}",
        run_id=run_id,
        extra={
            "private_engine": {"door_image": "x", "door_provenance": "y", "shared_engine_root": "z"},
            "terminal_contract": {"script_path": "run.mjs"},
        },
    )
    from coordinator_core.ops.workflow_fire import finalizer
    monkeypatch.setattr(finalizer, "verify_contract", lambda *a, **kw: None)
    priv_outcome = headless.execute(priv_record, terminal_runner=lambda *a: None, private_engine_factory=FakePrivate)
    assert priv_outcome["exit_code"] == 0, priv_outcome.get("error")
    assert priv_outcome["result"]["flag"] is False
    assert "verify.host_overlay requires unrestricted host execution" in priv_outcome["result"]["denial"]


def test_headless_dispatch_host_land_run_unrestricted_and_refusals(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
    from coordinator_core.ops.dispatch_emit.run_token import _digest
    from coordinator_core.ops.workflow_fire import finalizer, headless

    run_id = "ask-20261206T000002-abcdef"
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)

    # Seed a refusal file beside canonical params path to verify clear_refusal
    canonical = chan.params_path(tmp_path, run_id)
    assert canonical is not None
    canonical.parent.mkdir(parents=True, exist_ok=True)
    refusal_file = canonical.with_name(chan.REFUSAL_FILE_NAME)
    refusal_file.write_text("prior-refusal", encoding="utf-8")

    invoked = []

    def fake_invoke(op, params, repo, artifacts, timeout, **kwargs):
        invoked.append((op, params, repo))
        params_file = chan.params_path(repo, params["run_id"])
        assert params_file is not None and params_file.is_file()
        assert json.loads(params_file.read_text(encoding="utf-8")) == params
        assert not Path(params_file).with_name(chan.REFUSAL_FILE_NAME).exists()
        return {"committed": False, "sha": None, "refused": "dirty-tree"}

    monkeypatch.setattr(headless, "_invoke_source", fake_invoke)

    land_params = {
        "run_id": run_id,
        "run_token": "tok-secret-123",
        "script_path": "run.mjs",
        "inline_review": {"verdict": "pass"},
    }
    record_path, _ = _headless_record(
        tmp_path,
        f"const res = await engineOp('dispatch.host_land_run', {json.dumps(land_params)});\nreturn {{ land_reply: res }};",
        run_id=run_id,
    )
    outcome = headless.execute(record_path, terminal_runner=lambda *a: None)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert outcome["result"] == {"land_reply": {"committed": False, "sha": None, "refused": "dirty-tree"}}
    assert len(invoked) == 1 and invoked[0][0] == "dispatch.land_run"
    assert not refusal_file.exists()

    # Policy file env refuses dispatch.host_land_run
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(tmp_path / "policy.json"))
    (tmp_path / "policy_land").mkdir()
    policy_record, _ = _headless_record(
        tmp_path / "policy_land",
        f"return await engineOp('dispatch.host_land_run', {json.dumps(land_params)});",
        run_id=run_id,
    )
    policy_outcome = headless.execute(policy_record, terminal_runner=lambda *a: None)
    assert policy_outcome["exit_code"] == 1
    assert "dispatch.host_land_run requires unrestricted host execution" in policy_outcome["error"]
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)

    # Staged workflow: verify_contract is called and committed=False records refused_product
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    staged_run = tmp_path / "staged_run"
    staged_run.mkdir()
    manifest_digest = "a" * 64
    twin_rel = staged_twin_rel(run_id, manifest_digest)
    twin = staged_run / twin_rel
    twin.parent.mkdir(parents=True, exist_ok=True)
    twin.write_text(
        f"export const meta = {{}}; const res = await engineOp('dispatch.host_land_run', {json.dumps(land_params)}); return {{ land_reply: res }};",
        encoding="utf-8",
    )
    twin_sha = hashlib.sha256(twin.read_bytes()).hexdigest()
    verified_contracts = []
    monkeypatch.setattr(finalizer, "verify_contract", lambda repo, contract, **kw: verified_contracts.append(contract))

    staged_record, _ = _headless_record(
        staged_run,
        f"await engineOp('gate.host_run', {{}}); return await workflow({json.dumps({'scriptPath': str(twin)})});",
        run_id=run_id,
    )
    # Test via _host_gate mock so staged_binding and staged_contract are populated
    monkeypatch.setattr(
        headless,
        "_host_gate",
        lambda params, owner, op_dir, rem: (
            {"stage_reply": {
                "twin_path": twin_rel,
                "twin_sha256": twin_sha,
                "manifest_handle": {"path": "manifest.json", "sha256": manifest_digest},
            }},
            "gate-digest",
        ),
    )
    monkeypatch.setattr(
        finalizer,
        "snapshot_contract",
        lambda repo, script: {"files": {twin_rel: twin_sha, "manifest.json": manifest_digest}},
    )
    staged_outcome = headless.execute(staged_record, terminal_runner=lambda *a: None)
    assert staged_outcome["exit_code"] == 0, staged_outcome.get("error")
    assert len(verified_contracts) == 1
    assert _digest("tok-secret-123")  # ensure digest helper imported cleanly

    # Staged workflow: retired twin after committed=False allows retest-await + retry host_land_run and records landing sha
    retest_run = tmp_path / "retest_run"
    retest_run.mkdir()
    twin2 = retest_run / twin_rel
    twin2.parent.mkdir(parents=True, exist_ok=True)
    twin2.write_text(
        f"export const meta = {{}};\n"
        f"const first = await engineOp('dispatch.host_land_run', {json.dumps(land_params)});\n"
        f"const polled = await agent('poll retest', {{ phase: 'commit', label: 'retest-await', agentType: 'coordinator:test-runner' }});\n"
        f"const second = await engineOp('dispatch.host_land_run', {json.dumps(land_params)});\n"
        f"return {{ first, polled, second }};\n",
        encoding="utf-8",
    )
    twin2_sha = hashlib.sha256(twin2.read_bytes()).hexdigest()
    durable_calls = []
    call_count = {"n": 0}

    def fake_invoke_retest(op, params, repo, artifacts, timeout, **kwargs):
        if op == "dispatch.emit":
            emitted = Path(repo) / "emitted.mjs"
            emitted.write_text("export const meta = {};\n", encoding="utf-8")
            sha = hashlib.sha256(emitted.read_bytes()).hexdigest()
            emitted.with_name("emitted.mjs.emitted.json").write_text(
                json.dumps({"path": "emitted.mjs", "sha256": sha, "session_id": "caller-1"}),
                encoding="utf-8",
            )
            return {"path": "emitted.mjs", "sha256": sha, "run_id": run_id, "fire_args": {}}
        assert op == "dispatch.land_run"
        call_count["n"] += 1
        if call_count["n"] == 1:
            twin2.unlink(missing_ok=True)
            return {"committed": False, "sha": None, "awaiting": {"awaiting": "retest"}}
        return {"committed": True, "sha": "b" * 40}

    def fake_verify_contract(repo, contract, *, allow_retired=False):
        if not twin2.exists():
            if allow_retired:
                raise finalizer.StagedLeafMissing("retired")
            raise FileNotFoundError(str(twin2))

    monkeypatch.setattr(headless, "_invoke_source", fake_invoke_retest)
    monkeypatch.setattr(finalizer, "verify_contract", fake_verify_contract)
    monkeypatch.setattr(finalizer, "verify_durable_scope", lambda repo, contract, root: durable_calls.append((repo, root)))
    monkeypatch.setattr(
        headless,
        "_host_gate",
        lambda params, owner, op_dir, rem: (
            {"stage_reply": {
                "twin_path": twin_rel,
                "twin_sha256": twin2_sha,
                "manifest_handle": {"path": "manifest.json", "sha256": manifest_digest},
            }},
            "gate-digest",
        ),
    )
    monkeypatch.setattr(
        finalizer,
        "snapshot_contract",
        lambda repo, script: {"files": {twin_rel: twin2_sha, "manifest.json": manifest_digest}, "has_request": True},
    )
    retest_record, _ = _headless_record(
        retest_run,
        f"await engineOp('gate.host_run', {{}}); return await workflow({json.dumps({'scriptPath': str(twin2)})});",
        run_id=run_id,
    )
    retest_outcome = headless.execute(
        retest_record,
        agent_runner=lambda prompt, options, **kw: {"status": "pass"},
    )
    assert retest_outcome["exit_code"] == 0, retest_outcome.get("error")
    assert len(durable_calls) == 2
    assert retest_outcome["landing"] == {"committed": True, "sha": "b" * 40}


def test_headless_verify_host_test_leg_uses_owner_run_id(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import headless

    emitted_run_id = "ask-20261206T000003-abcdef"
    seen_run_ids = []
    monkeypatch.setattr(
        headless,
        "_verify_test_leg",
        lambda params, repo, op_dir, rem, *, run_id: seen_run_ids.append(run_id) or {"status": "pass", "run_id": run_id},
    )
    record_path, _ = _headless_record(
        tmp_path,
        f"return await engineOp('verify.host_test_leg', {{ targets: ['test_a.py'], out_path: 'state/warp/{emitted_run_id}/test-leg.json' }});",
        extra={"run_id": None, "emitted_root": {"run_id": emitted_run_id}},
    )
    outcome = headless.execute(record_path, terminal_runner=lambda *a: None)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert seen_run_ids == [emitted_run_id]
    assert outcome["result"] == {"status": "pass", "run_id": emitted_run_id}


def test_ask_stage_at_depth_zero_registers_staged_digests_and_binding(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel
    from coordinator_core.ops.workflow_fire import finalizer, headless

    # Runtime JS: depth-0 dispatch.ask_stage populates stagedDigests; depth-1 does not.
    js_dir = tmp_path / "js"
    js_dir.mkdir()
    twin_js = js_dir / "twin.staged-twin.workflow.mjs"
    twin_js.write_text(
        "export const meta = {};\n"
        "return { directRun: engineOp.directRun, stagedLateRows: engineOp.stagedLateRows === true };\n",
        encoding="utf-8",
    )
    twin_js_sha = hashlib.sha256(twin_js.read_bytes()).hexdigest()
    code, events, stderr = run_script(
        js_dir,
        (
            "export const meta = {};\n"
            "await engineOp('dispatch.ask_stage', {});\n"
            f"return await workflow({json.dumps({'scriptPath': str(twin_js)})});\n"
        ),
        answer=lambda req: {"twin_path": str(twin_js), "twin_sha256": twin_js_sha},
    )
    assert code == 0, (events, stderr)
    assert events[-1]["result"] == {"directRun": True, "stagedLateRows": True}

    nested_dir = tmp_path / "js_nested"
    nested_dir.mkdir()
    grandchild = nested_dir / "grandchild.staged-twin.workflow.mjs"
    grandchild.write_text(
        "export const meta = {};\n"
        "return { directRun: engineOp.directRun, stagedLateRows: engineOp.stagedLateRows === true };\n",
        encoding="utf-8",
    )
    grandchild_sha = hashlib.sha256(grandchild.read_bytes()).hexdigest()
    mid = nested_dir / "mid.mjs"
    mid.write_text(
        "export const meta = {};\n"
        "await engineOp('dispatch.ask_stage', {});\n"
        f"return await workflow({json.dumps({'scriptPath': str(grandchild)})});\n",
        encoding="utf-8",
    )
    code_nested, events_nested, stderr_nested = run_script(
        nested_dir,
        f"export const meta = {{}};\nreturn await workflow({json.dumps({'scriptPath': str(mid)})});\n",
        answer=lambda req: {"twin_path": str(grandchild), "twin_sha256": grandchild_sha},
    )
    assert code_nested == 0, (events_nested, stderr_nested)
    assert events_nested[-1]["result"] == {"directRun": False, "stagedLateRows": False}

    # Headless Python: depth-0 dispatch.ask_stage populates staged_binding and staged_contract.
    run_id = "ask-20261206T000004-abcdef"
    manifest_digest = "c" * 64
    twin_rel = staged_twin_rel(run_id, manifest_digest)
    py_dir = tmp_path / "py"
    py_dir.mkdir()
    twin_py = py_dir / twin_rel
    twin_py.parent.mkdir(parents=True, exist_ok=True)
    land_params = {"run_id": run_id, "run_token": "tok-secret-456", "plan_path": "docs/plans/p.md"}
    twin_py.write_text(
        f"export const meta = {{}};\nconst res = await engineOp('dispatch.host_land_run', {json.dumps(land_params)});\nreturn {{ land_reply: res }};\n",
        encoding="utf-8",
    )
    twin_py_sha = hashlib.sha256(twin_py.read_bytes()).hexdigest()

    verified_contracts = []
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)
    monkeypatch.setattr(chan, "materialize", lambda canonical, p: True)
    monkeypatch.setattr(chan, "clear_refusal", lambda path: None)
    monkeypatch.setattr(
        headless,
        "_invoke_source",
        lambda op, params, repo, op_dir, rem, **kw: (
            {
                "twin_path": twin_rel,
                "twin_sha256": twin_py_sha,
                "manifest_handle": {"path": "manifest.json", "sha256": manifest_digest},
            }
            if op == "dispatch.ask_stage"
            else {"committed": True, "sha": "d" * 40}
        ),
    )
    monkeypatch.setattr(
        finalizer,
        "snapshot_contract",
        lambda repo, script: {"files": {twin_rel: twin_py_sha, "manifest.json": manifest_digest}, "has_request": True},
    )
    monkeypatch.setattr(finalizer, "verify_contract", lambda repo, contract, **kw: verified_contracts.append(contract))

    record_path, _ = _headless_record(
        py_dir,
        f"await engineOp('dispatch.ask_stage', {{ run_id: {json.dumps(run_id)} }});\nreturn await workflow({json.dumps({'scriptPath': str(twin_py)})});",
        run_id=run_id,
    )
    outcome = headless.execute(record_path, terminal_runner=lambda *a: None)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert len(verified_contracts) == 1
    assert outcome["result"] == {"land_reply": {"committed": True, "sha": "d" * 40}}
