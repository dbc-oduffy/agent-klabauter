"""End-to-end stage routing per backend: engine_ask.submit -> fire params -> fired script's agent stages.

The spawn is stubbed at codex_runner.workflow._run_admitted, the seam the production run_agent calls with
the built argv, so the routing through record['backend'] is exercised for real.
"""
import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow as runner
from coordinator_core.ops.dispatch_emit import stage_family
from coordinator_core.ops.workflow_fire import backends, headless
from coordinator_core.ops import engine_ask_submit

STAGES = ('sizing', 'plan', 'execute', 'review', 'landing')
EXE = {'codex': 'fake-codex', 'grok': 'fake-grok', 'agy': 'fake-agy'}
SCRIPT = ("export const meta={};\n"
          + "".join(f"await phase('{s}'); await agent('do {s}',{{label:'{s}'}});\n" for s in STAGES)
          + "return {ok:true};")
SUBMIT = {'ask': 'x', 'ask_source': 'relayed', 'session_id': 'sess', 'caller': 'c', 'fire': True}


def test_backends_set_equals_stage_family():
    assert set(backends.BACKENDS) == set(stage_family.FAMILIES)


def _submit(tmp_path, monkeypatch, **extra):
    fired = []
    import coordinator_core.hooks._engine_ask_gates as gates
    import coordinator_core.ops.workflow_fire.op as op
    provider = extra.get("backend", "codex")
    if provider not in backends.BACKENDS:
        provider = "codex"
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda params, root: {
        "session_id": "sess", "caller": f"{provider}-em", "cwd": str(tmp_path),
    })
    monkeypatch.setattr(gates, 'submit_ask', lambda **k: {'script_path': 'run.mjs', 'sha256': 'abc', 'run_id': 'r1'})
    monkeypatch.setattr(op, '_workflow_fire', lambda params, cwd: fired.append(params) or {'fired': True})
    reply = engine_ask_submit._engine_ask_submit({**SUBMIT, 'cwd': str(tmp_path), **extra})
    return reply, fired


@pytest.mark.parametrize("provider,executor", [("codex", "headless"), ("claude", "claude")])
def test_issued_fire_defaults_to_the_persisted_provider(tmp_path, monkeypatch, provider, executor):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import authority, op

    run_id = "ask-20261217T181536-f7b44c"
    script = tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT, encoding="utf-8")
    ledger.start(tmp_path, run_id, verified_em_route={
        "version": 1, "session_id": "original-em", "provider": provider,
    })
    calls = []
    monkeypatch.setattr(authority, "require_fire_authority", lambda *a, **k: None)
    monkeypatch.setattr(op, "_fire_authorized", lambda *a, _plan, **k: calls.append(_plan) or {})
    request = {"script_path": str(script)}
    assert op._workflow_fire(request, tmp_path) == {}
    assert [(p["run_id"], p["backend"], p["executor"]) for p in calls] == [(run_id, provider, executor)]
    other = "claude" if provider == "codex" else "codex"
    assert op._workflow_fire({**request, "backend": other}, tmp_path)["refused"] == "routing-unresolved"
    assert len(calls) == 1


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_sessionless_retry_recovers_lineage_and_launches_the_same_provider(tmp_path, monkeypatch, provider):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import authority, fire, op

    parent, run_id = "ask-20261217T181536-f7b44c", "ask-20261217T181537-f7b44c"
    route = {"version": 1, "session_id": "original-em", "provider": provider}
    ledger.start(tmp_path, parent, verified_em_route=route)
    ledger.start(tmp_path, run_id, chain_parent=parent)
    script = tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    calls = []
    monkeypatch.setattr(headless, "start", lambda path, **kw: calls.append((kw["backend"], kw["refire"])) or {})
    monkeypatch.setattr(fire, "fire_workflow", lambda path, **kw: calls.append(("claude", kw["refire"])) or {})
    principal = authority.Principal("original-em", "em", {})
    assert op._fire_authorized({"script_path": str(script), "refire": True}, tmp_path, principal) == {}
    assert calls == [(provider, True)]
    assert ledger.verified_route(ledger.read_run(ledger.run_dir(tmp_path, run_id))) == route
    unrelated = script.with_name("ask-20261217T181538-f7b44c.workflow.mjs")
    result = op._fire_authorized({"script_path": str(unrelated)}, tmp_path, principal)
    assert result["refused"] == "routing-unresolved"
    assert calls == [(provider, True)]


def test_legacy_issued_fire_binds_only_the_authenticated_owner(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import authority, op

    run_id = "ask-20261217T181536-f7b44c"
    ledger.start(tmp_path, run_id, session_id="owner")
    script_path = str(tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs")
    session_id = "other"
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda *a: {
        "session_id": session_id, "caller": "codex-em",
    })
    calls, reconciled = [], []
    started = {"repo_root": str(tmp_path), "execution_started": True}
    monkeypatch.setattr(authority, "require_fire_authority", lambda *a, **k: None)
    monkeypatch.setattr(op, "_fire_authorized", lambda *a, _plan, **k: calls.append(_plan) or started)
    monkeypatch.setattr("coordinator_core.ask_spool.drain.settle_owner_resumed_hold",
                        lambda *args: reconciled.append(args))
    assert op._workflow_fire({"script_path": script_path}, tmp_path)["refused"] == "routing-unresolved"
    assert calls == [] and reconciled == []
    assert ledger.recorded_em_family(tmp_path, run_id) is None
    session_id = "owner"
    assert op._workflow_fire({"script_path": script_path}, tmp_path) == started
    assert reconciled == [(tmp_path, run_id)]
    assert calls[0]["backend"] == "codex"
    assert ledger.verified_route(ledger.read_run(ledger.run_dir(tmp_path, run_id))) == {
        "version": 1, "session_id": session_id, "provider": "codex",
    }


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("blocked", [None, "live-owner", "live-fire", "foreign-repo"])
def test_takeover_requires_same_repo_and_an_ended_owner(tmp_path, monkeypatch, verified, blocked):
    from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as ledger
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, write_run_stage_at
    from coordinator_core.ops.workflow_fire import authority, op
    from coordinator_core.session import liveness

    (tmp_path / ".git").mkdir()
    work = tmp_path / "pkg"
    work.mkdir()
    foreign = tmp_path / "other"
    (foreign / ".git").mkdir(parents=True)
    run_id = "ask-20261217T181536-f7b44c"
    previous = {"version": 1, "session_id": "previous", "provider": "claude"}
    current = {"version": 1, "session_id": "successor", "provider": "codex"}
    ledger.start(tmp_path, run_id, session_id="previous", verified_em_route=previous if verified else None)
    write_run_stage_at(ledger.run_dir(tmp_path, run_id), "minted", session_id="previous")
    script = tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT, encoding="utf-8")
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda *_: {
        "session_id": "successor", "caller": "codex-em",
    })
    monkeypatch.setattr(engine_ask_submit, "_registered_host", lambda *_: {
        "cwd": str(foreign if blocked == "foreign-repo" else work),
    })
    principal = authority.Principal("successor", "em", {})
    monkeypatch.setattr(authority, "require_fire_authority", lambda *_a, **_kw: principal)
    monkeypatch.setattr(liveness, "session_live", lambda sid: blocked == "live-owner" and sid == "previous")
    monkeypatch.setattr(halted_run, "fire_live", lambda *_: blocked == "live-fire")
    calls = []
    monkeypatch.setattr(headless, "start", lambda _, **kw: calls.append(kw) or {"fire_id": "owned", "notify_to": kw["notify_to"]})
    ordinary = op._workflow_fire({"script_path": str(script)}, tmp_path)
    assert ordinary["refused"] == "routing-unresolved" and calls == []
    assert ("live EM session previous" if blocked == "live-owner" else "takeover: true") in ordinary["reason"]
    result = op._workflow_fire({"script_path": str(script), "takeover": True}, tmp_path)
    record = ledger.read_run(ledger.run_dir(tmp_path, run_id))
    if blocked:
        assert result["refused"] == "routing-unresolved" and calls == []
        assert ledger.verified_route(record) == (previous if verified else None)
        assert "previous_em_route" not in record
    else:
        assert result["fire_id"] == "owned" and calls[0]["backend"] == "codex"
        assert calls[0]["caller_session_id"] == "successor" and calls[0]["notify_to"] == "successor"
        assert ledger.verified_route(record) == current
        assert record["previous_em_route"]["session_id"] == "previous"
        assert read_run_stage(tmp_path, run_id)["session_id"] == "successor"


@pytest.mark.parametrize("live", [False, True])
def test_takeover_can_recover_a_legacy_unknown_owner(tmp_path, monkeypatch, live):
    from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import authority, op

    (tmp_path / ".git").mkdir()
    run_id = "ask-20261217T181536-f7b44c"
    record_dir = ledger.run_dir(tmp_path, run_id)
    record_dir.mkdir(parents=True)
    (record_dir / "run-stage.json").write_text('{"stage":"minted"}', encoding="utf-8")
    script = tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT, encoding="utf-8")
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda *_: {
        "caller": "codex-em", "session_id": "successor",
    })
    monkeypatch.setattr(engine_ask_submit, "_registered_host", lambda *_: {"cwd": str(tmp_path)})
    monkeypatch.setattr(authority, "require_fire_authority", lambda *_a, **_k: authority.Principal("successor", "em", {}))
    monkeypatch.setattr(halted_run, "fire_live", lambda *_: live)
    monkeypatch.setattr(headless, "start", lambda _, **kw: {"fire_id": "recovered", "notify_to": kw["notify_to"]})
    default = op._workflow_fire({"script_path": str(script)}, tmp_path)
    assert default["refused"] == "routing-unresolved" and "takeover: true" in default["reason"]
    result = op._workflow_fire({"script_path": str(script), "takeover": True}, tmp_path)
    if live:
        assert result["refused"] == "routing-unresolved" and "live driver" in result["reason"]
        assert ledger.read_run(record_dir) is None
    else:
        assert result["fire_id"] == "recovered"
        assert ledger.read_run(record_dir)["previous_em_route"]["session_id"] == "unknown"


@pytest.mark.parametrize("provider,alternate", [("claude", "codex"), ("codex", "claude")])
def test_worker_policy_reroutes_without_changing_authenticated_owner(tmp_path, monkeypatch, provider, alternate):
    from coordinator_core.hooks import _engine_ask_gates
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire import authority, op

    constraint = tmp_path / ".coordinator" / "worker-families.json"
    constraint.parent.mkdir()
    constraint.write_text(json.dumps({"forbid": [provider]}), encoding="utf-8")
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda *_: {
        "session_id": "owner", "caller": f"{provider}-em", "cwd": str(tmp_path),
    })
    run_id = "ask-20261217T181536-f7b44c"
    script = tmp_path / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT, encoding="utf-8")

    def mint(**kwargs):
        route = kwargs["queue_fire"]["verified_em_route"]
        ledger.start(tmp_path, run_id, verified_em_route=route)
        return {"run_id": run_id, "script_path": str(script), "sha256": hashlib.sha256(script.read_bytes()).hexdigest()}

    monkeypatch.setattr(_engine_ask_gates, "submit_ask", mint)
    result = engine_ask_submit._engine_ask_submit({"ask": "build it", "fire": False}, tmp_path)
    assert result["worker_family_rerouted"]["from"] == provider
    assert result["worker_family_rerouted"]["to"] == alternate
    record = ledger.read_run(ledger.run_dir(tmp_path, run_id))
    assert ledger.verified_route(record) == {
        "version": 1, "session_id": "owner", "provider": provider, "worker_provider": alternate,
    }
    assert result["fire_params"]["backend"] == alternate
    calls = []
    principal = authority.Principal("owner", "em", {})
    monkeypatch.setattr(authority, "require_fire_authority", lambda *_a, **_kw: principal)
    monkeypatch.setattr(headless, "start", lambda _, **kw: calls.append(kw) or {"fire_id": "routed", "notify_to": kw["notify_to"]})
    assert op._workflow_fire(result["fire_params"], tmp_path)["fire_id"] == "routed"
    assert calls[0]["backend"] == alternate and calls[0]["caller_session_id"] == "owner"


def _fire_record(tmp_path, backend):
    source = tmp_path / 'run.mjs'
    source.write_text(SCRIPT, encoding='utf-8')
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    path = tmp_path / 'record.json'
    path.write_text(json.dumps({
        'fire_id': 'test', 'script_path': str(source), 'script_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'repo_root': str(tmp_path), 'artifact_dir': str(artifacts), 'backend': backend,
        'journal_path': str(artifacts / 'journal.jsonl'), 'timeout_s': 30}), encoding='utf-8')
    return path


def _stub_spawn(monkeypatch, spawned):
    for name, attr in (('grok', 'resolve_grok'), ('agy', 'resolve_agy'), ('codex', 'resolve_codex')):
        monkeypatch.setattr(runner, attr, lambda *a, _n=name, **k: [EXE[_n]])
    monkeypatch.setattr(runner, 'preflight_auth', lambda **k: None)

    def fake(argv, prompt, *, backend, artifact_dir, stdout, **kw):
        spawned.append((backend, argv[0]))
        if backend == 'grok':
            stdout.write(json.dumps({'text': 'done'}).encode())
        elif backend == 'agy':
            stdout.write(json.dumps({'event': 'result', 'result': {'status': 'success', 'response': 'done'}}).encode())
        else:
            (artifact_dir / 'last.txt').write_text('done', encoding='utf-8')
        return SimpleNamespace(pid=1, returncode=0)
    monkeypatch.setattr(runner, '_run_admitted', fake)


@pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')
@pytest.mark.parametrize('backend', ['grok', 'agy', None])
def test_every_stage_routes_to_the_named_family_only(tmp_path, monkeypatch, backend):
    extra = {'caller': 'codex-em'} if backend is None else {'backend': backend}
    reply, fired = _submit(tmp_path, monkeypatch, **extra)
    assert 'refused' not in reply and len(fired) == 1
    expected = backend or 'codex'
    assert fired[0]['backend'] == expected
    if backend == 'agy':
        (Path.home() / '.gemini').mkdir()
        monkeypatch.setenv('COORDINATOR_SCRATCH_ROOT_PIN', str(tmp_path / 'agy-scratch'))
    spawned = []
    _stub_spawn(monkeypatch, spawned)
    result = headless.execute(_fire_record(tmp_path, fired[0]['backend']), terminal_runner=lambda *a: {})
    assert result['exit_code'] == 0, result.get('error')
    assert spawned == [(expected, EXE[expected])] * len(STAGES)


def test_unknown_backend_refused_and_never_fires(tmp_path, monkeypatch):
    reply, fired = _submit(tmp_path, monkeypatch, backend='gemini')
    assert reply['refused'] == 'bad-request' and 'grok' in reply['reason'] and 'agy' in reply['reason']
    assert 'mistral' in reply['reason'] and 'muse' in reply['reason']
    assert fired == []


@pytest.mark.parametrize('caller,family', [('muse', 'muse'), ('muse-em', 'muse'), ('mistral', 'mistral'), ('mistral-em', 'mistral'), ('vibe-em', None)])
def test_caller_family_resolves_muse_and_mistral(caller, family):
    assert engine_ask_submit._caller_family(caller) == family


@pytest.mark.parametrize('backend', ['mistral', 'muse'])
def test_submit_accepts_mistral_and_muse_and_fires_with_that_backend(tmp_path, monkeypatch, backend):
    reply, fired = _submit(tmp_path, monkeypatch, backend=backend)
    assert 'refused' not in reply and len(fired) == 1 and fired[0]['backend'] == backend
