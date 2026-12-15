import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.workflow_fire import headless
from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_raw_host_gate import emitted, submitted


@pytest.mark.parametrize("verdict", [
    {"arm": "s", "halt": None, "resume_plan": "docs/plans/actual.md", "resume_rows": []},
    {"arm": None, "halt": {"kind": "refusal", "reason": "actual refusal"}, "resume_plan": None, "resume_rows": None},
])
def test_host_gate_receipt_rejects_missing_and_foreign_binding(tmp_path, monkeypatch, verdict):
    artifacts = tmp_path / "gate"
    record = {"run_id": "own-run", "fire_id": "own-fire", "repo_root": str(tmp_path),
              "script_path": str(tmp_path / "root.mjs"), "script_sha256": "a" * 64,
              "caller_session_id": "own-caller", "backend": "claude"}
    params = {"run_id": "own-run", "require_live_token": True, "sizing_path": "sizing.yaml",
              "family": "codex"}

    def run(argv, **kwargs):
        assert argv[0] != "claude-fixture", "host gate invoked the Claude CLI"
        assert argv[1:4] == ["-P", "-m", "coordinator_core.ops.workflow_fire.cold_operation"]
        request, response = map(Path, argv[-2:])
        assert json.loads(request.read_text(encoding="utf-8")) == {
            "op": "dispatch.ask_gate", "params": params, "repo_root": str(tmp_path),
        }
        response.write_text(json.dumps({
            "jsonrpc": "2.0", "id": 1, "result": verdict,
        }), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(headless.shutil, "which", lambda executable: "claude-fixture")
    monkeypatch.setattr(headless.subprocess, "run", run)
    receipt = artifacts / "consumed.json"
    with pytest.raises(ValueError, match="missing"):
        headless._read_host_gate_receipt(receipt, record, None)
    result, digest = headless._host_gate(params, record, artifacts, 1)
    evidence = headless._read_host_gate_receipt(receipt, record, digest)
    assert result == verdict and evidence["arm"] == verdict["arm"]
    assert evidence["stage"] == "gate"
    assert evidence["provider"] == "claude"
    assert json.loads((artifacts / "response.json").read_text(encoding="utf-8"))["result"] == result
    assert evidence["artifacts"]["response"]["result"] == result
    assert evidence["artifacts"]["request"]["params"] == params
    assert evidence["artifacts"]["warm_route"]["route"] == "cold"
    assert "loggedIn" not in evidence
    assert evidence["process_exit_code"] == 0
    original = receipt.read_text(encoding="utf-8")
    for field, value in [("run_id", "other-run"), ("fire_id", "other-fire"),
                         ("script_path", "other.mjs"), ("script_sha256", "b" * 64),
                         ("caller_session_id", "other-caller"),
                         ("stage", "review"), ("operation", "dispatch.emit"),
                         ("provider", "codex")]:
        foreign = {**json.loads(original), field: value}
        headless._save(receipt, foreign)
        with pytest.raises(ValueError, match="binding"):
            headless._read_host_gate_receipt(receipt, record, digest)
    headless._save(receipt, {**json.loads(original), "arm": "xs"})
    with pytest.raises(ValueError, match="content mismatch"):
        headless._read_host_gate_receipt(receipt, record, digest)
    headless._save(receipt, {**json.loads(original), "process_exit_code": 1})
    changed_digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="successful observed exit"):
        headless._read_host_gate_receipt(receipt, record, changed_digest)
    with pytest.raises(ValueError, match="binding"):
        headless._host_gate({**params, "run_id": "other-run"}, record, artifacts, 1)
    with pytest.raises(ValueError, match="binding"):
        headless._host_gate({**params, "require_live_token": False}, record, artifacts, 1)

    receipt.write_text(original, encoding="utf-8")
    (artifacts / "response.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="response artifact content mismatch"):
        headless._read_host_gate_receipt(receipt, record, digest)


@pytest.mark.parametrize("outcome", ["admitted", "spent", "api key", "missing auth", "invalid auth", "failed exit"])
def test_codex_fire_admission_and_receipt_without_claude(tmp_path, monkeypatch, outcome):
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    path = record(tmp_path, (
        "const gate = await engineOp('gate.host_run', {run_id:'ask-1', require_live_token:true, family:'claude'});"
        "const receipt = await engineOp('gate.host_receipt', {});"
        "return {arm:gate.arm, receipt};"
    ))
    owner = json.loads(path.read_bytes())
    owner["run_id"] = "ask-1"
    path.write_text(json.dumps(owner), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_RUNNER_ALLOW_API_KEY", raising=False)
    mode = "apikey" if outcome == "api key" else "chatgpt"
    if outcome != "missing auth":
        (tmp_path / "auth.json").write_text(
            "invalid json" if outcome == "invalid auth" else json.dumps({"auth_mode": mode}),
            encoding="utf-8",
        )
    live_checks = []

    def is_live(repo, run_id):
        live_checks.append((repo, run_id))
        return outcome != "spent"

    monkeypatch.setattr(run_token, "is_live", is_live)
    real_which = headless.shutil.which
    claude_checks = []

    def which(name, *args, **kwargs):
        if name == "claude":
            claude_checks.append(name)
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(headless.shutil, "which", which)
    calls = []

    def run(argv, **kwargs):
        assert argv[1:4] == ["-P", "-m", "coordinator_core.ops.workflow_fire.cold_operation"]
        request, response = map(Path, argv[-2:])
        calls.append(json.loads(request.read_text(encoding="utf-8")))
        if outcome == "failed exit":
            raise subprocess.CalledProcessError(7, argv)
        response.write_text(json.dumps({"result": {"arm": "s", "halt": None}}), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(headless.subprocess, "run", run)
    fire = headless.execute(path)
    assert claude_checks == []
    receipts = list(Path(owner["artifact_dir"]).glob("operations/*/consumed.json"))
    if outcome == "admitted":
        assert fire["exit_code"] == 0, fire.get("error")
        assert len(receipts) == 1
        assert fire["result"]["arm"] == "s"
        receipt = fire["result"]["receipt"]
        assert receipt["provider"] == "codex"
        assert receipt["script_sha256"] == owner["script_sha256"]
        assert receipt["fire_id"] == owner["fire_id"]
        assert "loggedIn" not in receipt
        assert receipt["codex_auth_preflight"] == "passed"
        assert receipt["process_exit_code"] == 0
    else:
        assert fire["exit_code"] == 1
        assert not receipts
        error = {"spent": "live run", "api key": "API key", "missing auth": "Codex auth",
                 "invalid auth": "Codex auth", "failed exit": "exit status 7"}[outcome]
        assert error in fire["error"]
    if outcome in {"api key", "missing auth", "invalid auth"}:
        assert not calls
        assert not live_checks
    else:
        assert live_checks == [(tmp_path, "ask-1")]
        assert calls == [{"op": "dispatch.ask_gate", "repo_root": str(tmp_path), "params": {
            "run_id": "ask-1", "require_live_token": True, "family": "claude",
        }}]


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_emitted_codex_root_consumes_real_gate_without_claude(emitted, tmp_path, monkeypatch):
    from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import REL, _put_sizing
    from coordinator_core.ipc import PYTEST_UNSTAMPED_DISPATCH_ENV
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_raw_host_gate import assembled
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    script, args, root, actual = emitted
    run_id = actual["run_id"]
    _put_sizing(root)
    assert run_token.is_live(root, run_id)
    path = record(tmp_path, "")
    owner = json.loads(path.read_bytes())
    owner.update(run_id=run_id, repo_root=str(root), script_path=str(script), args=args,
                 caller_session_id="11111111-2222-3333-4444-555555555555",
                 script_sha256=hashlib.sha256(script.read_bytes()).hexdigest())
    path.write_text(json.dumps(owner), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv(PYTEST_UNSTAMPED_DISPATCH_ENV, "1")
    (tmp_path / "auth.json").write_text('{"auth_mode":"chatgpt"}', encoding="utf-8")
    original_which = shutil.which
    claude_checks = []

    def which(name, *args, **kwargs):
        if name == "claude":
            claude_checks.append(name)
            return None
        return original_which(name, *args, **kwargs)

    monkeypatch.setattr(headless.shutil, "which", which)
    original_run = subprocess.run
    cold_module = "coordinator_core.ops.workflow_fire.cold_operation"

    def run(argv, **kwargs):
        if argv[1:4] == ["-P", "-m", cold_module]:
            # Enable the source checkout in the child while running the real cold broker.
            bootstrap = (
                "import runpy; from coordinator_core.ipc import allow_unstamped_dispatch_under_pytest; "
                "assert allow_unstamped_dispatch_under_pytest(); "
                f"runpy.run_module({cold_module!r}, run_name='__main__', alter_sys=True)"
            )
            argv = [argv[0], "-P", "-c", bootstrap, *argv[4:]]
        return original_run(argv, **kwargs)

    monkeypatch.setattr(headless.subprocess, "run", run)

    def worker(prompt, options, **kwargs):
        if options["label"] == "size":
            return assembled(sizing_path=REL)
        raise RuntimeError("fixture stops after the emitted root consumes its gate")

    fire = headless.execute(path, agent_runner=worker)
    assert not claude_checks
    receipts = list(Path(owner["artifact_dir"]).glob("operations/*/consumed.json"))
    assert len(receipts) == 1, fire.get("error")
    receipt_path, = receipts
    digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    evidence = headless._read_host_gate_receipt(receipt_path, owner, digest)
    assert evidence["provider"] == "codex"
    assert evidence["process_exit_code"] == 0
    assert evidence["artifacts"]["request"]["params"]["sizing_path"] == REL
    assert evidence["artifacts"]["response"]["result"]["arm"] == "xs"
    events = [json.loads(line) for line in Path(owner["journal_path"]).read_text(encoding="utf-8").splitlines()]
    receipt_call, = [event for event in events if event.get("type") == "invoke"
                     and event.get("op") == "gate.host_receipt"]
    receipt_reply, = [event for event in events if event.get("type") == "agent-response"
                      and event.get("id") == receipt_call["id"]]
    assert receipt_reply["result"]["result_sha256"] == evidence["result_sha256"]


def test_native_nested_workflow_cannot_claim_host_gate(tmp_path):
    from coordinator_core.ops.workflow_fire.tests.test_headless_runtime import run_script

    child = tmp_path / "child.mjs"
    child.write_text("""export const meta = {};
if (engineOp.directRun || engineOp.hostGateOwned || engineOp.hostWorkflow) throw new Error('authority leak');
return await engineOp('gate.host_run', {run_id:'foreign', require_live_token:true});
""", encoding="utf-8")
    code, events, _ = run_script(tmp_path, "export const meta = {};\nreturn await workflow({scriptPath: "
                                 + json.dumps(str(child)) + "});")
    assert code == 1
    assert not any(event["type"] == "invoke" for event in events)
    assert "Nested workflows do not own host operations" in events[-1]["error"]


@pytest.mark.parametrize("change", ["none", "script", "manifest", "commit request", "foreign read"])
def test_commit_worker_requires_gate_issued_staged_bytes(tmp_path, monkeypatch, change):
    import hashlib
    from coordinator_core.ops.dispatch_emit import nested_run_contract, reply_sidecar
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    run_id = "ask-1"
    source = "export const meta={};\n// coordinator:ask-run-manifest v1 state/warp/ask-1/manifest.json\n" + nested_run_contract.STAGED_INLINE_SLOT + "\nawait agent('work',{}); return await agent('commit',{phase:'commit'});"
    if change == "foreign read":
        source = source.replace("await agent('work',{});", "await engineOp('workflow.staged_late_rows',{run_id:'other'});")
    base = tmp_path / "scratch/warp/ask-1.workflow.mjs"
    base.parent.mkdir(parents=True)
    base.write_bytes(source.encode())
    manifest = tmp_path / "state/warp/ask-1/manifest.json"
    marker = base.parent / "request.txt"
    marker.write_text("fixture request", encoding="utf-8")
    reply_sidecar.write_reply(tmp_path, manifest, {"rows": [], "run_dir": "state/warp/ask-1",
                              "review_declared_paths": [], "marker_path": "scratch/warp/request.txt"})
    stage = {}
    stage["manifest_handle"], stage["twin_path"] = reply_sidecar.handle_and_twin(
        tmp_path, manifest, source_receipt=stage)
    child = tmp_path / stage["twin_path"]
    assert stage["twin_sha256"] == hashlib.sha256(child.read_bytes()).hexdigest()
    if change == "script":
        child.write_bytes(child.read_bytes() + b"\n")
    path = record(tmp_path, "const gate=await engineOp('gate.host_run',{});"
                  "return await workflow({scriptPath:gate.stage_reply.twin_path});")
    row = json.loads(path.read_bytes())
    path.write_text(json.dumps({**row, "run_id": run_id}))
    monkeypatch.setattr(headless, "_host_gate", lambda *args: ({"stage_reply": stage}, "fixture"))
    calls = []
    def worker(prompt, options, **kwargs):
        calls.append(prompt)
        if prompt == "work" and change in ("manifest", "commit request"):
            target = manifest if change == "manifest" else marker
            target.write_bytes(target.read_bytes() + b"\n")
        return {}
    result = headless.execute(path, agent_runner=worker, terminal_runner=lambda *args: None)
    if change == "script":
        assert result["exit_code"] == 1 and "differs from host-issued" in result["error"]
        assert calls == []
    elif change == "foreign read":
        assert result["exit_code"] == 1 and "host-issued staged run" in result["error"]
        assert calls == []
    elif change in ("manifest", "commit request"):
        assert result["exit_code"] == 1 and "changed after fire" in result["error"]
        assert calls == ["work"]
    else:
        assert result["exit_code"] == 0, result.get("error")
        assert calls == ["work", "commit"]


@pytest.mark.parametrize("binding, accepted", [
    ({"depth": 0, "script_path": "/r/resume.mjs", "script_sha256": "a" * 64}, True),
    ({"depth": 0, "script_path": "/r/foreign.mjs", "script_sha256": "a" * 64}, False),
    ({"depth": 0, "script_path": "/r/resume.mjs", "script_sha256": "b" * 64}, False),
    ({"depth": 2, "script_path": "/r/resume.mjs", "script_sha256": "a" * 64}, False),
    ({"depth": 1, "script_path": "/r/twin.mjs", "script_sha256": "c" * 64}, True),
    ({"depth": 0, "script_path": "/r/twin.mjs", "script_sha256": "c" * 64}, True),
    (None, False),
])
def test_staged_commit_binding_accepts_issuing_root_only(binding, accepted):
    staged = {"depth": 1, "script_path": "/r/twin.mjs", "script_sha256": "c" * 64}
    root = {"script_path": "/r/resume.mjs", "script_sha256": "a" * 64}
    assert headless._is_staged_commit_binding(binding, staged, root) is accepted


@pytest.mark.parametrize("root", ["staged twin", "resume root"])
def test_resumed_depth0_commit_worker_binding(tmp_path, monkeypatch, root):
    import hashlib
    from coordinator_core.ops.dispatch_emit import nested_run_contract, reply_sidecar
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    run_id = "ask-1"
    body = ("const gate=await engineOp('gate.host_run',{});"
            "await agent('work',{}); return await agent('commit',{phase:'commit'});")
    source = ("export const meta={};\n// coordinator:ask-run-manifest v1 state/warp/ask-1/manifest.json\n"
              + nested_run_contract.STAGED_INLINE_SLOT + "\n" + body)
    base = tmp_path / "scratch/warp/ask-1.workflow.mjs"
    base.parent.mkdir(parents=True)
    base.write_bytes(source.encode())
    manifest = tmp_path / "state/warp/ask-1/manifest.json"
    (base.parent / "request.txt").write_text("fixture request", encoding="utf-8")
    reply_sidecar.write_reply(tmp_path, manifest, {"rows": [], "run_dir": "state/warp/ask-1",
                              "review_declared_paths": [], "marker_path": "scratch/warp/request.txt"})
    stage = {}
    stage["manifest_handle"], stage["twin_path"] = reply_sidecar.handle_and_twin(
        tmp_path, manifest, source_receipt=stage)
    twin = tmp_path / stage["twin_path"]
    path = record(tmp_path, body)
    row = json.loads(path.read_bytes())
    if root == "staged twin":
        row["script_path"] = str(twin)
        row["script_sha256"] = hashlib.sha256(twin.read_bytes()).hexdigest()
    else:
        resume = tmp_path / "resume-script.workflow.mjs"
        resume.write_bytes(Path(row["script_path"]).read_bytes())
        row["script_path"] = str(resume)
        assert row["script_path"] != str(twin)
        assert row["script_sha256"] != hashlib.sha256(twin.read_bytes()).hexdigest()
    path.write_text(json.dumps({**row, "run_id": run_id}))
    monkeypatch.setattr(headless, "_host_gate", lambda *args: ({"stage_reply": stage}, "fixture"))
    calls = []
    def worker(prompt, options, **kwargs):
        calls.append(prompt)
        return {}
    result = headless.execute(path, agent_runner=worker, terminal_runner=lambda *args: None)
    assert result["exit_code"] == 0, result.get("error")
    assert calls == ["work", "commit"]


def _indeterminate_fire(tmp_path, monkeypatch, script, gate_wrapper, run_fails=False):
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    path = record(tmp_path, script)
    owner = json.loads(path.read_bytes())
    owner["run_id"] = "ask-1"
    path.write_text(json.dumps(owner), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_RUNNER_ALLOW_API_KEY", raising=False)
    (tmp_path / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt"}), encoding="utf-8")
    monkeypatch.setattr(run_token, "is_live", lambda repo, run_id: True)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if run_fails:
            raise subprocess.CalledProcessError(7, argv)
        Path(argv[-1]).write_text(json.dumps({"result": {"arm": "s", "halt": None}}), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(headless.subprocess, "run", run)
    real_gate = headless._host_gate
    monkeypatch.setattr(headless, "_host_gate", lambda *args: gate_wrapper(real_gate, *args))
    return headless.execute(path), calls, owner


_RECEIPT_AFTER_RUN = (
    "let cut = null;"
    "try { await engineOp('gate.host_run', {run_id:'ask-1', require_live_token:true, family:'claude'}); }"
    "catch (error) { cut = String(error && error.message || error); }"
    "try { const receipt = await engineOp('gate.host_receipt', {});"
    " return {arm: receipt.arm, cut}; }"
    "catch (error) { return {error: String(error && error.message || error), cut}; }"
)


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_indeterminate_host_run_raising_after_consumed_write_is_recovered(tmp_path, monkeypatch):
    def gate(real, *args):
        real(*args)
        raise RuntimeError("reply cut after consumed.json")

    fire, calls, _ = _indeterminate_fire(tmp_path, monkeypatch, _RECEIPT_AFTER_RUN, gate)
    assert fire["exit_code"] == 0, fire.get("error")
    assert fire["result"]["arm"] == "s"
    assert "reply cut" in fire["result"]["cut"]
    assert len(calls) == 1


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_indeterminate_host_receipt_waits_for_running_host_run(tmp_path, monkeypatch):
    import time

    def gate(real, *args):
        time.sleep(1.0)
        return real(*args)

    script = (
        "const running = engineOp('gate.host_run', {run_id:'ask-1', require_live_token:true, family:'claude'});"
        "await new Promise((resolve) => setTimeout(resolve, 300));"
        "const receipt = await engineOp('gate.host_receipt', {});"
        "await running;"
        "return {arm: receipt.arm};"
    )
    fire, calls, _ = _indeterminate_fire(tmp_path, monkeypatch, script, gate)
    assert fire["exit_code"] == 0, fire.get("error")
    assert fire["result"]["arm"] == "s"
    assert len(calls) == 1


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_indeterminate_host_run_failed_before_write_raises_typed_error_without_refire(tmp_path, monkeypatch):
    fire, calls, _ = _indeterminate_fire(
        tmp_path, monkeypatch, _RECEIPT_AFTER_RUN, lambda real, *args: real(*args), run_fails=True)
    assert fire["exit_code"] == 0, fire.get("error")
    error = fire["result"]["error"]
    assert "host gate outcome indeterminate" in error
    assert "never refire gate.host_run" in error
    assert "receipt missing" not in error
    assert len(calls) == 1


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_host_receipt_without_started_host_run_still_reports_missing(tmp_path, monkeypatch):
    script = (
        "try { await engineOp('gate.host_receipt', {}); return {}; }"
        "catch (error) { return {error: String(error && error.message || error)}; }"
    )
    fire, calls, _ = _indeterminate_fire(tmp_path, monkeypatch, script, lambda real, *args: real(*args))
    assert "host gate receipt missing" in fire["result"]["error"]
    assert calls == []


def test_host_gate_waits_out_handover_pending(tmp_path, monkeypatch):
    """A handover_pending gate reply (a publish handover in flight) is retried, bounded,
    honoring retry_after -- never a fatal 'no typed result' (fire 18dd9ce burned on it)."""
    artifacts = tmp_path / "gate"
    record = {"run_id": "own-run", "fire_id": "own-fire", "repo_root": str(tmp_path),
              "script_path": str(tmp_path / "root.mjs"), "script_sha256": "a" * 64,
              "caller_session_id": "own-caller", "backend": "claude"}
    params = {"run_id": "own-run", "require_live_token": True, "sizing_path": "sizing.yaml",
              "family": "codex"}
    verdict = {"arm": "s", "halt": None, "resume_plan": "docs/plans/actual.md", "resume_rows": []}
    replies = [
        {"status": "handover_pending", "retry_after": 7},
        {"status": "handover_pending"},  # no retry_after: fallback wait
        verdict,
    ]

    def run(argv, **kwargs):
        response = Path(argv[-1])
        response.write_text(json.dumps({
            "jsonrpc": "2.0", "id": 1, "result": replies.pop(0),
        }), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    sleeps: list[float] = []
    monkeypatch.setattr(headless.shutil, "which", lambda executable: "claude-fixture")
    monkeypatch.setattr(headless.subprocess, "run", run)
    monkeypatch.setattr(headless.time, "sleep", lambda s: sleeps.append(s))
    result, digest = headless._host_gate(params, record, artifacts, 60)
    assert result == verdict
    assert sleeps == [7.0, headless._HOST_GATE_HANDOVER_WAIT_FALLBACK_S]
    assert headless._read_host_gate_receipt(artifacts / "consumed.json", record, digest)["arm"] == "s"


def test_host_gate_handover_pending_persists_loud(tmp_path, monkeypatch):
    """Three handover_pending replies in a row raise loudly (naming the publish handover),
    never the misleading 'host gate returned no typed result'."""
    artifacts = tmp_path / "gate"
    record = {"run_id": "own-run", "fire_id": "own-fire", "repo_root": str(tmp_path),
              "script_path": str(tmp_path / "root.mjs"), "script_sha256": "a" * 64,
              "caller_session_id": "own-caller", "backend": "claude"}
    params = {"run_id": "own-run", "require_live_token": True, "sizing_path": "sizing.yaml",
              "family": "codex"}

    def run(argv, **kwargs):
        response = Path(argv[-1])
        response.write_text(json.dumps({
            "jsonrpc": "2.0", "id": 1, "result": {"status": "handover_pending", "retry_after": 1},
        }), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(headless.shutil, "which", lambda executable: "claude-fixture")
    monkeypatch.setattr(headless.subprocess, "run", run)
    monkeypatch.setattr(headless.time, "sleep", lambda s: None)
    with pytest.raises(ValueError, match="handover_pending"):
        headless._host_gate(params, record, artifacts, 60)
