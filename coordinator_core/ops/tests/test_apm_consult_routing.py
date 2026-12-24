"""apm.consult routes to the caller's checkout: op scope show_top, and a real dispatch_message from a foreign engine cwd.

The detached worker spawn is intercepted; the recorded request is then run through the worker, and the ruling it
authors is fed to plan.signoff on the same caller checkout.
"""
import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import ipc, run_scratch
from coordinator_core.testing import git_setup
from coordinator_core.codex_runner import workflow
from coordinator_core.ops import apm_consult
from coordinator_core.ops import plan_signoff as signoff_mod
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import em_family as em_family_mod
from coordinator_core.ops.tests.test_plan_signoff import PLAN
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

VERDICT = "Proceed with the narrower cut"
THREAD = "0192a3b4-c5d6-7e8f-9a0b-1c2d3e4f5a6b"
SYNTH = "7f6e5d4c-3b2a-4190-8f7e-6d5c4b3a2910"


def _git_repo(path):
    path.mkdir(parents=True)
    git_setup.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True, **no_console_creationflags())
    return path


def test_apm_consult_scope_is_show_top():
    assert ipc.OP_KEY_SCOPE["apm.consult"] == "show_top"


@pytest.fixture
def foreign(tmp_path, monkeypatch):
    engine = _git_repo(tmp_path / "engine")
    caller = _git_repo(tmp_path / "caller")
    scratch = tmp_path / "scratch"
    spawned = []

    def run_admitted(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        stdout.write(json.dumps({"is_error": False, "structured_output": {
            "verdict": VERDICT, "rationale": "because"}}).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    def spawn(repo_root, script, args=None, **kw):
        spawned.append((repo_root, list(args or [])))
        return True

    monkeypatch.setattr(em_family_mod, "em_family", lambda repo_root: "claude")
    monkeypatch.setattr(apm_consult, "_installed", lambda family: True)
    monkeypatch.setattr(run_scratch, "configured", lambda key: str(scratch))
    monkeypatch.setattr(session_core, "attributable_session_id", lambda cwd=None: "sid-1")
    monkeypatch.setattr(detached_spawn, "spawn_detached", spawn)
    monkeypatch.setattr(workflow, "_run_admitted", run_admitted)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    monkeypatch.chdir(engine)
    return engine, caller, spawned


def _submit(caller):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "apm.consult",
           "params": {"verb": "submit", "question": "Which cut?"}, "_origin_worktree": str(caller)}
    return asyncio.run(ipc.dispatch_message(msg))


def test_submit_from_a_foreign_cwd_targets_the_caller_checkout(foreign):
    engine, caller, spawned = foreign
    out = _submit(caller)
    assert "result" in out, out
    assert len(spawned) == 1
    spawn_root, args = spawned[0]
    assert spawn_root == str(caller.resolve())
    request = json.loads(open(args[0], encoding="utf-8").read())
    assert request["repo_root"] == str(caller.resolve())
    assert request["repo_root"] != str(engine.resolve())


def test_ruling_lands_in_the_caller_and_signoff_consumes_it_there(foreign, monkeypatch):
    engine, caller, spawned = foreign
    out = _submit(caller)
    request_path = spawned[0][1][0]

    assert apm_consult.run_worker(Path(request_path)) == 0
    done = apm_consult._apm_consult({"verb": "result", "consult_id": out["result"]["consult_id"]})
    assert done["status"] == "done"
    ruling = caller / done["ruling_ref"]
    assert ruling.is_file() and VERDICT in ruling.read_text(encoding="utf-8")
    assert not (engine / "state").exists()
    assert not (engine / done["ruling_ref"]).exists()

    (caller / "docs/plans").mkdir(parents=True)
    (caller / "docs/plans/p.md").write_text(PLAN, encoding="utf-8")
    monkeypatch.setattr(signoff_mod, "main_worktree_root", lambda r: r)
    res = signoff_mod._handler({"plan_path": "docs/plans/p.md", "target": {"rows": ["A1"]}, "source": "apm",
                                "on": "2026-10-09", "apm_ruling": done["verdict"],
                                "ruling_ref": done["ruling_ref"]}, caller)
    assert res["applied"] is True
    assert (caller / res["plan"]).is_file()
    assert (caller / done["ruling_ref"]).is_file()


@pytest.fixture
def warm_codex(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry

    scratch = tmp_path / "scratch"
    repo = _git_repo(tmp_path / "repo")
    spawned, argvs = [], []

    def run_admitted(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        argvs.append(list(argv))
        stdout.write(json.dumps({"is_error": False, "structured_output": {
            "verdict": VERDICT, "rationale": "because"}}).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    monkeypatch.setattr(apm_consult, "_installed", lambda family: True)
    monkeypatch.setattr(run_scratch, "configured", lambda key: str(scratch))
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda root, script, args=None, **kw: spawned.append(list(args or [])) or True)
    monkeypatch.setattr(workflow, "_run_admitted", run_admitted)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: {"session_id": sid, "role": "em"} if sid == THREAD else None)
    monkeypatch.setattr(host_session_registry, "lookup_claude", lambda sid: None)
    return repo, spawned, argvs


def _warm_submit(repo, env):
    from coordinator_core.warm.entry_seam import per_request_state

    with per_request_state(env=env, warm_served=True, isolated=False):
        return apm_consult._apm_consult({"verb": "submit", "question": "Which cut?"}, repo)


def test_warm_native_codex_em_with_a_synthesized_generic_session_prepares_the_codex_launcher(warm_codex):
    repo, spawned, argvs = warm_codex
    out = _warm_submit(repo, {"COORDINATOR_SESSION_ID": THREAD, "CODEX_THREAD_ID": THREAD})
    request = json.loads(open(spawned[0][0], encoding="utf-8").read())
    assert request["family"] == "codex"
    apm_consult.run_worker(Path(spawned[0][0]))
    assert out["consult_id"] and len(argvs) == 1
    assert Path(argvs[0][0]).name == "codex" and argvs[0][1] == "exec"


@pytest.mark.parametrize("env", [
    {"COORDINATOR_SESSION_ID": SYNTH, "CODEX_THREAD_ID": THREAD},
    {"COORDINATOR_SESSION_ID": THREAD},
])
def test_warm_unresolved_family_is_a_typed_refusal_and_never_claude(warm_codex, env):
    from coordinator_core.ipc import CallerFacingValidationError

    repo, spawned, argvs = warm_codex
    with pytest.raises(CallerFacingValidationError, match="family is unresolved"):
        _warm_submit(repo, env)
    assert spawned == [] and argvs == []


def test_a_resolved_family_outside_the_read_only_set_still_takes_the_first_installed(foreign, monkeypatch):
    engine, caller, spawned = foreign
    monkeypatch.setattr(em_family_mod, "em_family", lambda repo_root: "mistral")
    out = _submit(caller)
    request = json.loads(open(spawned[0][1][0], encoding="utf-8").read())
    assert "result" in out and request["family"] == "claude"


def test_a_common_dir_or_none_scope_would_not_route_to_the_caller(foreign, monkeypatch):
    engine, caller, spawned = foreign
    monkeypatch.setitem(ipc._OP_KEY_SCOPE, "apm.consult", "none")
    _submit(caller)
    assert spawned[0][0] != str(caller.resolve())
