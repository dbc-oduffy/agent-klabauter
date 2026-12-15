"""engine_ask.submit at default arguments from a fresh top-level `codex exec` EM."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.session import core, external_registry, host_session_registry
from coordinator_core.testing.tmp_git_repo import init_tmp_git_repo

THREAD_ID = "01a223e7-4e18-7972-9314-d23bcbc2244b"
RUN_ID = "run-abc123"
_IDENTITY_VARS = (
    "COORDINATOR_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
    "GROK_SESSION_ID", "COORDINATOR_AGENT_SESSION", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE",
    "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_PROVIDER",
    "COORDINATOR_ALLOW_HEADLESS_EM_TOKEN",
)
_ASK = {"ask": "build the thing", "ask_source": "pm"}


@pytest.fixture
def codex_em(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A top-level Codex host with its own live SessionStart registration."""
    import psutil
    from coordinator_core.hooks import _engine_ask_gates

    host_markers = tuple(var for var in os.environ if var.startswith(("CLAUDE", "CODEX")))
    for var in (*_IDENTITY_VARS, *host_markers):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    registration = {
        "session_id": THREAD_ID, "provider": "codex", "role": "em",
        "pid": 701, "start_epoch": 1.0, "cwd": str(tmp_path),
    }
    monkeypatch.setattr(external_registry, "lookup", lambda sid: registration if sid == THREAD_ID else None)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: external_registry.lookup(sid))
    proc = SimpleNamespace(pid=701, name=lambda: "node", cmdline=lambda: ["node", "codex.js"],
                           create_time=lambda: 1.0, is_running=lambda: True, parent=lambda: None)
    monkeypatch.setattr(psutil, "Process", lambda *a, **k: proc)

    script = tmp_path / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")
    payloads: list[dict] = []

    def evaluate(payload):
        payloads.append(payload)
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, f"Submitted to the engine as run {RUN_ID}. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)
    submit_ask = _engine_ask_gates.submit_ask
    submitted: list[dict] = []

    def record_submit(**kwargs):
        submitted.append(kwargs)
        return submit_ask(**kwargs)

    monkeypatch.setattr(_engine_ask_gates, "submit_ask", record_submit)
    started: list[dict] = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: started.append(k) or {"fire_id": "f" * 32, "state": "running"})
    return SimpleNamespace(root=tmp_path, script=script, payloads=payloads, started=started,
                           submitted=submitted, monkeypatch=monkeypatch)


def _stage(root: Path, params: dict) -> None:
    staged = root / ".coordinator-local" / "em-submit.json"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(json.dumps(params), encoding="utf-8")


def _submit_default(em: SimpleNamespace) -> dict:
    _stage(em.root, _ASK)
    return op._engine_ask_submit({}, em.root)


def _submit_staged(em: SimpleNamespace) -> dict:
    init_tmp_git_repo(em.root)
    _stage(em.root, {**_ASK, "session_id": THREAD_ID})
    stdout, stderr, code = _dispatch_argv(
        ["engine_ask.submit", "--params-file", ".coordinator-local/em-submit.json"],
        str(em.root), allow_warm=False,
    )
    assert code == 0, (stdout, stderr)
    return json.loads(stdout)["result"]


def _submit_as_worker(em: SimpleNamespace) -> dict:
    em.monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    return op._engine_ask_submit({**_ASK, "session_id": THREAD_ID, "caller": "codex-em", "backend": "codex", "cwd": str(em.root)}, em.root)


def test_default_invocation_resolves_session_id_from_the_codex_thread(codex_em) -> None:
    result = _submit_default(codex_em)
    assert "refused" not in result, result
    assert codex_em.payloads[0]["session_id"] == THREAD_ID


def test_explicit_codex_session_id_is_accepted(codex_em) -> None:
    codex_em.monkeypatch.setenv("CODEX_SESSION_ID", THREAD_ID)
    result = op._engine_ask_submit({**_ASK, "session_id": THREAD_ID}, codex_em.root)
    assert "refused" not in result, result
    assert codex_em.started[0]["caller_session_id"] == THREAD_ID


def test_default_invocation_resolves_backend_codex(codex_em) -> None:
    result = _submit_default(codex_em)
    assert "refused" not in result, result
    assert result["fire_params"]["backend"] == "codex"
    assert codex_em.started[0]["backend"] == "codex"


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("case", ["registered", "inferred-session", "mismatch", "worker", "invalid-grant"])
def test_default_submit_with_canonical_session_and_installed_registry(codex_em, warm, case):
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.warm.entry_seam import per_request_state

    init_tmp_git_repo(codex_em.root)
    env = {"CODEX_THREAD_ID": THREAD_ID}
    if warm:
        env["COORDINATOR_SESSION_ID"] = THREAD_ID
    if case == "invalid-grant":
        env.update(COORDINATOR_SESSION_ID=THREAD_ID, COORDINATOR_ALLOW_HEADLESS_EM_TOKEN="invalid")
    sid = "23895a0a-d9ed-432c-b3b1-264dc5447eea" if case == "mismatch" else THREAD_ID
    role = "worker" if case == "worker" else "em"
    codex_em.monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(THREAD_ID, role, env))

    def missing_registry(*args):
        raise ImportError("host_session_registry is absent from this installed engine")

    codex_em.monkeypatch.setattr(host_session_registry, "lookup", missing_registry)
    _stage(codex_em.root, _ASK if case == "inferred-session" else {**_ASK, "session_id": sid})
    with per_request_state(env=env, warm_served=warm, isolated=True):
        result = op._engine_ask_submit({}, codex_em.root)

    if case in ("registered", "inferred-session"):
        assert result.get("fire", {}).get("fire_id") == "f" * 32, result.get("fire_error", result)
        assert codex_em.submitted[0]["caller"] == "codex-em"
        assert len(codex_em.started) == 1 and codex_em.started[0]["caller_session_id"] == THREAD_ID
    else:
        assert result["refused"] == "bad-request", result
        assert not codex_em.payloads and not codex_em.started


def test_default_submit_preserves_native_claude_family(codex_em):
    from coordinator_core.ops.workflow_fire import authority

    env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": THREAD_ID}
    codex_em.monkeypatch.delenv("CODEX_THREAD_ID")
    codex_em.monkeypatch.setenv("CLAUDECODE", "1")
    codex_em.monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", THREAD_ID)
    codex_em.monkeypatch.setattr(external_registry, "lookup", lambda sid: None)
    codex_em.monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(THREAD_ID, "em", env))
    _stage(codex_em.root, {**_ASK, "fire": False})

    result = op._engine_ask_submit({}, codex_em.root)

    assert result["fire_params"]["backend"] == "claude"
    assert codex_em.submitted[0]["caller"] == "claude-em"
    assert op._start_route("claude").kind == "native"
    assert not codex_em.started


def test_staged_file_cli_passes_fire_authority_and_returns_a_fire_id(codex_em) -> None:
    result = _submit_staged(codex_em)
    assert "fire_error" not in result, result
    assert result["fire"]["fire_id"] == "f" * 32
    assert codex_em.started[0]["caller_session_id"] == THREAD_ID


def test_role_worker_is_refused_before_mint_or_fire(codex_em) -> None:
    result = _submit_as_worker(codex_em)
    assert result["refused"] == "bad-request" and "engine-fire-refused" in result["reason"], result
    assert codex_em.payloads == []
    assert codex_em.started == []


def test_unregistered_codex_thread_cannot_resolve_default_authority(codex_em) -> None:
    codex_em.monkeypatch.setattr(external_registry, "lookup", lambda sid: None)
    result = _submit_default(codex_em)
    assert result["refused"] == "bad-request", result
    assert codex_em.payloads == []
    assert codex_em.started == []


def test_a_refused_launch_returns_mint_receipt_without_a_fire_id(codex_em) -> None:
    def refuse_launch(*args, **kwargs):
        raise ValueError("verified launch refused")

    codex_em.monkeypatch.setattr(headless, "start", refuse_launch)
    result = _submit_default(codex_em)
    assert result["run_id"] == RUN_ID
    expected = {
        "run_id": RUN_ID,
        "script_path": str(codex_em.script),
        "expected": hashlib.sha256(codex_em.script.read_bytes()).hexdigest(),
        "notify_to": THREAD_ID,
        "executor": "headless",
        "backend": "codex",
        "caller_session_id": THREAD_ID,
    }
    assert {key: result["fire_params"][key] for key in expected} == expected
    assert "verified launch refused" in result["fire_error"]
    assert "fire" not in result
    assert result["fire_id"] is None


@pytest.mark.parametrize("explicit_session", [False, True])
def test_verified_codex_keeps_backend_with_inherited_claude_marker(codex_em, explicit_session):
    codex_em.monkeypatch.setenv("CLAUDECODE", "1")
    params = {**_ASK, "session_id": THREAD_ID}
    result = op._engine_ask_submit(params, codex_em.root) if explicit_session else _submit_default(codex_em)
    assert "refused" not in result, result
    assert result["fire_params"]["backend"] == "codex", result
    assert codex_em.started[0]["backend"] == "codex"


def test_unregistered_mixed_caller_cannot_acquire_em_authority(codex_em):
    codex_em.monkeypatch.setenv("CLAUDECODE", "1")
    codex_em.monkeypatch.setattr(external_registry, "lookup", lambda sid: None)
    result = _submit_default(codex_em)
    assert result["refused"] == "bad-request", result
    assert codex_em.payloads == []
    assert codex_em.started == []


@pytest.mark.parametrize(
    "generic, extra_env, accepted",
    [
        (None, {}, True),
        (THREAD_ID, {}, True),
        (THREAD_ID, {"CLAUDECODE": "1"}, True),
        ("a9fb7e67-b0d0-4edf-a990-ce0ebd80b3fd", {}, False),
        (THREAD_ID, {"COORDINATOR_ALLOW_HEADLESS_EM_TOKEN": "invalid"}, False),
        (THREAD_ID, {"COORDINATOR_AGENT_ROLE": "worker"}, False),
    ],
)
def test_native_codex_submit_defaults_under_warm_caller_projection(codex_em, generic, extra_env, accepted):
    from coordinator_core.warm.caller_context import merge_env_axis, resolve_caller_context
    from coordinator_core.warm.entry_seam import per_request_state

    env = {"CODEX_THREAD_ID": THREAD_ID, **extra_env}
    if generic:
        env["COORDINATOR_SESSION_ID"] = generic
    caller = merge_env_axis(resolve_caller_context(), env)
    assert caller.env["COORDINATOR_SESSION_ID"] == (generic or THREAD_ID)
    with per_request_state(env=caller.env, session_id=caller.session_id, warm_served=True, isolated=True):
        result = _submit_default(codex_em)
    if accepted:
        assert "refused" not in result, result
        assert result["fire_params"]["backend"] == "codex"
        assert codex_em.started[0]["caller_session_id"] == THREAD_ID
    else:
        assert result["refused"] == "bad-request", result
        assert codex_em.payloads == [] and codex_em.started == []


@pytest.mark.parametrize("row", [
    None,
    {"session_id": THREAD_ID, "provider": "claude", "role": "em"},
])
def test_warm_native_alias_requires_a_codex_registration(codex_em, row):
    from coordinator_core.warm.entry_seam import per_request_state

    codex_em.monkeypatch.setattr(external_registry, "lookup", lambda sid: row if sid == THREAD_ID else None)
    env = {"CODEX_THREAD_ID": THREAD_ID, "COORDINATOR_SESSION_ID": THREAD_ID}
    with per_request_state(env=env, session_id=THREAD_ID, warm_served=True, isolated=True):
        result = _submit_default(codex_em)

    assert result["refused"] == "bad-request", result
    assert codex_em.payloads == [] and codex_em.started == []
