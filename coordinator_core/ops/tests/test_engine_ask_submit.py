"""engine_ask.submit: the explicit-argument door onto the shared engine-ask gates."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import _engine_ask_gates as gates
from coordinator_core.testing import git_setup
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import deny, rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.win_portability import no_console_creationflags

OP = "engine_ask.submit"
_CALLER_PRINCIPAL = authority.caller_principal


def _allow(script, context: str = "Submitted to the engine as run run-abc123. It runs."):
    envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, context)
    envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
    return envelope


@pytest.fixture(autouse=True)
def verified_caller(monkeypatch: pytest.MonkeyPatch, session_family) -> None:
    from coordinator_core.ops.workflow_fire import authority

    # Each test supplies its own caller; do not inherit the launcher worker's identity.
    for marker in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID",
                   "COORDINATOR_SESSION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setattr(
        authority, "caller_principal",
        lambda *_: authority.Principal("sess-1", "em", {"COORDINATOR_AGENT_VENDOR": session_family["family"]}),
    )


@pytest.fixture(autouse=True)
def refused_asks_stay_out_of_the_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_dispatch` names the real checkout as worktree; a refused ask would be left in its spool."""
    from coordinator_core.ops import engine_ask_submit

    real = engine_ask_submit._spool_unresolved
    monkeypatch.setattr(
        engine_ask_submit, "_spool_unresolved",
        lambda params, root, missing: real(params, tmp_path if root is not None else None, missing),
    )


@pytest.fixture(autouse=True)
def session_family() -> dict:
    return {"family": "codex"}


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "run.mjs"
    path.write_bytes(b"export const meta = {}\n")
    return path


@pytest.fixture
def params(tmp_path: Path) -> dict[str, str]:
    return {
        "ask": "build the thing",
        "ask_source": "pm",
        "session_id": "sess-1",
        "caller": "codex-em",
        "cwd": str(tmp_path),
    }


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch, script):
    """Payloads the gates received; the answer is an allow naming `script`."""
    payloads: list[dict] = []

    def evaluate(payload):
        payloads.append(payload)
        return _allow(script)

    monkeypatch.setattr(hook, "evaluate", evaluate)
    return payloads


def _dispatch(params, *, worktree=Path(__file__).resolve().parents[3]):
    msg = {
        "jsonrpc": "2.0", "id": 1, "method": OP, "params": params,
        "_origin_worktree": str(worktree),
    }
    reply = asyncio.run(dispatch_message(msg))
    assert "result" in reply, reply
    return reply["result"]


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_submit_hands_verified_route_to_initial_admission(params, seen, monkeypatch, provider):
    monkeypatch.setattr(
        authority, "caller_principal",
        lambda *_: authority.Principal("sess-1", "em", {}),
    )
    monkeypatch.setattr(op, "_registered_host", lambda _: {"provider": provider})
    result = _dispatch({"ask": params["ask"], "cwd": params["cwd"], "fire": False})
    assert result["fire_params"]["backend"] == provider
    assert seen[0]["queue_fire"]["verified_em_route"] == {
        "version": 1, "session_id": "sess-1", "provider": provider,
    }


def test_submit_selectors_cannot_authenticate_an_em(params, seen, monkeypatch):
    monkeypatch.setattr(authority, "caller_principal", lambda *_: authority.Principal(None, "unknown", {}))
    result = _dispatch({**params, "backend": "codex"})
    assert result["routing_status"] == "routing-unresolved"
    assert result["fire_state"] == "refused"
    assert seen == []


def test_submit_returns_run_handle_through_dispatch(params, script, seen) -> None:
    result = _dispatch({**params, "fire": False})
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    assert result.pop("fire_id") is None
    assert result.pop("fire_state") == "minted"
    assert result.pop("next_action").endswith("workflow.fire using this reply's fire_params.")
    assert result.pop("advice")
    assert result == {
        "fire_params": {"script_path": str(script), "expected": digest, "notify_to": "sess-1",
                        "executor": "headless", "backend": "codex", "caller_session_id": "sess-1",
                        "run_id": "run-abc123"},
        "run_id": "run-abc123",
        "script_path": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
    }
    sent = seen[0]
    assert sent["tool_name"] == "Workflow" and sent["session_id"] == "sess-1" and sent["cwd"] == params["cwd"]
    assert sent["tool_input"]["args"] == {"ask": "build the thing", "source": "pm"}


def test_sizing_submission_carries_no_source_and_the_hook_args(params, seen) -> None:
    del params["ask"], params["ask_source"]
    params.update(sizing="state/sizings/x.yaml", stop_after="plan", em_context="ctx", fire=False)
    _dispatch(params)
    assert seen[0]["tool_input"]["args"] == {"sizing": "state/sizings/x.yaml", "stop_after": "plan", "em_context": "ctx"}


def test_gate_deny_is_a_named_refusal_with_the_gate_text(params, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook, "evaluate", lambda payload: deny("PreToolUse", "Run r1 is already working it."))
    result = _dispatch(params)
    assert result["refused"] == "gate-refused" and "Run r1 is already working it." in result["reason"]


def test_fresh_reaches_the_hook_so_a_cancelled_predecessor_can_be_refired(params, seen) -> None:
    del params["ask"], params["ask_source"]
    params.update(sizing="state/sizings/x.yaml", fresh=True, fire=False)
    _dispatch(params)
    assert seen[0]["tool_input"]["args"] == {"sizing": "state/sizings/x.yaml", "fresh": True}


@pytest.mark.parametrize(
    "mutate",
    [
        {"ask_source": None},
        {"ask_source": "operator"},
        {"session_id": ""},
        {"caller": None},
        {"cwd": "relative/dir"},
        {"sizing": "state/sizings/x.yaml"},
    ],
)
def test_bad_request_is_refused_before_any_gate_runs(params, seen, mutate) -> None:
    result = _dispatch({**params, **mutate})
    assert result["refused"] == "bad-request" and result["reason"]
    assert seen == []


def test_unknown_param_is_refused_by_name(params, seen) -> None:
    msg = {"jsonrpc": "2.0", "id": 1, "method": OP, "params": {**params, "bogus": 1}}
    error = asyncio.run(dispatch_message(msg))["error"]
    assert error["code"] == -32602 and "bogus" in error["message"]


def test_subagent_caller_reaches_the_hook_refusal(params) -> None:
    result = _dispatch({**params, "agent_id": "sub-1"})
    assert result["refused"] == "gate-refused"
    assert "subagent" in result["reason"].lower() and "cannot submit" in result["reason"].lower()


@pytest.mark.parametrize(
    "answer",
    [{}, {"hookSpecificOutput": {"permissionDecision": "allow"}}, {"hookSpecificOutput": {"updatedInput": {}}}],
)
def test_an_answer_without_a_run_is_never_an_empty_reply(params, monkeypatch: pytest.MonkeyPatch, answer) -> None:
    monkeypatch.setattr(hook, "evaluate", lambda payload: answer)
    result = _dispatch(params)
    assert result and result["refused"] == "no-run"


def test_gate_exception_is_a_named_refusal(params, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(payload):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(hook, "evaluate", boom)
    result = _dispatch(params)
    assert result["refused"] == "gate-refused" and "disk gone" in result["reason"]


def test_fire_hands_the_sha256_to_workflow_fire(params, script, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f1"},
    )
    result = _dispatch({**params, "fire": True})
    assert calls == [{"script_path": str(script), "expected": result["sha256"], "notify_to": "sess-1", "executor": "headless", "backend": "codex", "caller_session_id": "sess-1", "run_id": "run-abc123"}]
    assert result["fire"] == {"fire_id": "f1"}


def test_default_fire_preserves_native_run_binding(params, script, monkeypatch):
    args = {"repoRoot": params["cwd"], "runToken": "a" * 32}
    envelope = _allow(script)
    envelope["hookSpecificOutput"]["updatedInput"]["args"] = args
    monkeypatch.setattr(hook, "evaluate", lambda payload: envelope)
    calls = []
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.op._workflow_fire",
                        lambda p, repo_root=None: calls.append((p, repo_root)) or {"fire_id": "native"})
    result = _dispatch(params)
    fire, root = calls[0]
    assert "fire" not in params and "executor" not in params and "backend" not in params
    assert fire["args"] == args and fire["run_id"] == result["run_id"]
    assert fire["expected"] == result["sha256"]
    assert fire["executor"] == "headless" and fire["backend"] == "codex"
    assert root == Path(params["cwd"])


def test_codex_em_fire_runs_through_the_real_fire_authority(params, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    from coordinator_core.ops.workflow_fire import authority, headless
    from coordinator_core.session import host_session_registry

    sid = "01a1d4b3-17b4-7621-84cd-aa8e05a1cecc"
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(sid, "em", {"COORDINATOR_AGENT_VENDOR": "codex"}))
    monkeypatch.setattr(host_session_registry, "lookup", lambda s: {"session_id": s, "pid": 7})
    monkeypatch.setattr(psutil, "Process", lambda pid: type("P", (), {"cmdline": lambda self: ["node", "codex.js"]})())
    started = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: started.append(k) or {"fire_id": "f1", "state": "running", "notify_to": sid})
    result = _dispatch({**params, "session_id": sid, "fire": True})
    assert "fire_error" not in result and result["fire"]["fire_id"] == "f1"
    assert started[0]["caller_session_id"] == sid


@pytest.mark.parametrize(
    "family,argv",
    [("codex", ["node", "codex.js"]), ("agy", ["agy"]), ("grok", ["grok"])],
)
def test_default_submit_fires_for_each_non_claude_family(params, seen, monkeypatch: pytest.MonkeyPatch, family, argv) -> None:
    import psutil

    from coordinator_core.ops.workflow_fire import authority, headless
    from coordinator_core.session import host_session_registry

    sid = "01a1d4b3-17b4-7621-84cd-aa8e05a1cecc"
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(sid, "em", {"COORDINATOR_AGENT_VENDOR": family}))
    monkeypatch.setattr(host_session_registry, "lookup", lambda s: {"session_id": s, "pid": 7})
    monkeypatch.setattr(psutil, "Process", lambda pid: type("P", (), {"cmdline": lambda self: argv})())
    started = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: started.append(k) or {"fire_id": "f1", "state": "running", "notify_to": sid})
    assert "fire" not in params
    result = _dispatch({**params, "session_id": sid, "caller": f"{family}-em", "backend": family})
    assert "fire_error" not in result and result["fire"]["fire_id"] == "f1"
    assert started[0]["caller_session_id"] == sid


@pytest.mark.parametrize("family,argv", [("agy", ["agy"]), ("grok", ["grok"])])
def test_unverified_family_em_default_submit_names_the_refusal(params, seen, monkeypatch: pytest.MonkeyPatch, family, argv) -> None:
    from coordinator_core.ops.workflow_fire import authority, headless
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "unknown", {}))
    monkeypatch.setattr(host_session_registry, "lookup", lambda s: None)
    monkeypatch.setattr(headless, "start", lambda *a, **k: pytest.fail("fired an unverified caller"))
    result = _dispatch({**params, "caller": f"{family}-em", "backend": family})
    assert result["routing_status"] == "routing-unresolved" and seen == []


def test_fire_false_mints_without_firing(params, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: pytest.fail("fired a fire:false submission"),
    )
    result = _dispatch({**params, "fire": False})
    assert result["run_id"] == "run-abc123" and "fire" not in result and "fire_error" not in result
    continuation = result["fire_params"]
    assert continuation["executor"] == "headless"
    assert continuation["backend"] == "codex"
    assert continuation["caller_session_id"] == params["session_id"]
    assert continuation["expected"] == result["sha256"]


@pytest.mark.parametrize("fire", ["false", "", 0, 1, None])
def test_non_bool_fire_is_refused_before_any_gate_runs(params, seen, fire) -> None:
    result = _dispatch({**params, "fire": fire})
    assert result["refused"] == "bad-request" and "fire" in result["reason"]
    assert seen == []


def test_returned_fire_refusal_is_copied_to_top_level_fire_error(params, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: {"refused": "lease-held", "reason": "another fire holds the lease"},
    )
    result = _dispatch(params)
    assert result["run_id"] == "run-abc123"
    assert result["fire_error"] == "lease-held: another fire holds the lease"


def test_family_em_caller_without_a_verified_session_is_refused_at_fire(params, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import authority, headless
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "unknown", {}))
    monkeypatch.setattr(host_session_registry, "lookup", lambda s: None)
    monkeypatch.setattr(headless, "start", lambda *a, **k: pytest.fail("fired an unverified caller"))
    result = _dispatch({**params, "fire": True})
    assert result["routing_status"] == "routing-unresolved" and seen == []


@pytest.mark.parametrize("backend", ["claude", "grok", "agy"])
def test_fire_carries_a_backend_equal_to_the_callers_family(params, seen, session_family, monkeypatch: pytest.MonkeyPatch, backend) -> None:
    session_family["family"] = backend
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f1"},
    )
    _dispatch({**params, "caller": f"{backend}-em", "fire": True, "backend": backend, "executor": "headless"})
    assert [c["backend"] for c in calls] == [backend]


@pytest.mark.parametrize("caller,expected", [
    ("grok", "grok"), ("grok-em", "grok"), ("agy", "agy"), ("agy-em", "agy"),
    ("claude", "claude"), ("claude-em", "claude"), ("codex-em", "codex"),
])
def test_omitted_backend_follows_the_callers_family(params, seen, session_family, monkeypatch: pytest.MonkeyPatch, caller, expected) -> None:
    session_family["family"] = expected
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f1"},
    )
    assert "backend" not in params
    _dispatch({**params, "caller": caller, "executor": "headless"})
    assert [c["backend"] for c in calls] == [expected]


def test_explicit_backend_off_the_callers_family_is_refused(params, seen, session_family, monkeypatch: pytest.MonkeyPatch) -> None:
    session_family["family"] = "grok"
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: pytest.fail("fired an off-family backend"),
    )
    result = _dispatch({**params, "caller": "grok-em", "backend": "claude"})
    assert result["refused"] == "bad-request" and "grok" in result["reason"] and "drop backend" in result["reason"]
    assert seen == []


def test_session_family_beats_the_callers_named_family(params, seen, session_family, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f1"},
    )
    session_family["family"] = "claude"
    _dispatch({**params, "caller": "grok-em", "executor": "headless"})
    assert [c["backend"] for c in calls] == ["claude"]


@pytest.mark.parametrize("override", [{"backend": "mistral"}, {"backend": "codex"}, {"executor": "claude", "backend": "claude"}])
def test_claude_em_cannot_move_its_run_off_claude_but_may_name_claude(params, seen, session_family, monkeypatch: pytest.MonkeyPatch, override) -> None:
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f1"},
    )
    session_family["family"] = "claude"
    result = _dispatch({**params, "caller": "claude-em", **override})
    if override["backend"] == "claude":
        assert "refused" not in result and [c["backend"] for c in calls] == ["claude"]
    else:
        assert result["refused"] == "bad-request" and "claude" in result["reason"] and calls == []


def test_non_claude_em_cannot_take_the_claude_executor(params, seen, session_family, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: pytest.fail("fired off-family"),
    )
    session_family["family"] = "codex"
    result = _dispatch({**params, "executor": "claude"})
    assert result["refused"] == "bad-request" and "drop executor" in result["reason"]


@pytest.mark.parametrize("caller", ["gemini-em", "operator", "codex-emx"])
def test_unknown_caller_without_backend_is_refused_never_codex(params, seen, session_family, monkeypatch: pytest.MonkeyPatch, caller) -> None:
    session_family["family"] = None
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: pytest.fail("fired without a resolvable backend"),
    )
    result = _dispatch({**params, "caller": caller})
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


@pytest.mark.parametrize("backend", ["gemini", "", None])
def test_unknown_backend_is_refused_naming_the_set(params, seen, backend) -> None:
    result = _dispatch({**params, "backend": backend})
    assert result["refused"] == "bad-request" and "codex|claude|grok|agy" in result["reason"]
    assert seen == []


def test_fire_uses_explicit_notification_peer(params, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f1"},
    )
    _dispatch({**params, "fire": True, "notify_to": "other-peer"})
    assert calls[0]["notify_to"] == "other-peer"


@pytest.mark.parametrize("target", ["", "  ", 17, []])
def test_bad_notification_target_never_submits(params, seen, target) -> None:
    result = _dispatch({**params, "fire": True, "notify_to": target})
    assert result["refused"] == "bad-request"
    assert seen == []


@pytest.mark.parametrize("fire_reply", [None, {}, {"fire_id": "  "}])
def test_requested_fire_requires_a_waitable_handle(params, seen, monkeypatch, fire_reply):
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.op._workflow_fire",
                        lambda *a, **kw: fire_reply)
    result = _dispatch(params)
    assert result["run_id"] == "run-abc123"
    assert "fire_id" in result["fire_error"]


def test_failed_fire_keeps_the_run_handle(params, seen, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(p, repo_root=None):
        raise ValueError("drift")

    monkeypatch.setattr("coordinator_core.ops.workflow_fire.op._workflow_fire", refuse)
    result = _dispatch({**params, "fire": True})
    assert result["run_id"] == "run-abc123" and result["fire_error"] == "ValueError: drift"


def test_indeterminate_fire_preserves_the_warm_reconciliation_handle(params, seen, monkeypatch) -> None:
    from coordinator_core.warm.sandboxed_spawn import SpawnIndeterminate

    error = {
        "code": -32004,
        "message": "warm workflow.fire timed out",
        "data": {"dispatch_key": "dispatch-1", "reconcile": "dispatch.request_status"},
    }

    def indeterminate(p, repo_root=None):
        raise SpawnIndeterminate(p["run_id"], error)

    monkeypatch.setattr("coordinator_core.ops.workflow_fire.op._workflow_fire", indeterminate)
    result = _dispatch({**params, "fire": True})
    assert result["run_id"] == "run-abc123"
    assert result["fire"] == {"state": "indeterminate", "run_id": "run-abc123", "error": error}
    assert "reconcile before retrying" in result["fire_error"]


def test_refusal_never_fires(params, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook, "evaluate", lambda payload: deny("PreToolUse", "no"))
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: pytest.fail("fired a refused submission"),
    )
    assert _dispatch({**params, "fire": True})["refused"] == "gate-refused"


def test_op_runs_the_gates_through_the_shared_function(params, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(gates, "submit_ask", lambda **kw: seen.append(kw) or {"refused": "no-run", "reason": "x"})
    assert op._engine_ask_submit(params)["refused"] == "no-run"
    assert seen[0]["caller"] == "codex-em" and seen[0]["ask_source"] == "pm"


@pytest.fixture
def launcher_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A granted headless EM: returns the env a launcher-spawned codex EM carries."""
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant

    monkeypatch.setenv(grant.SETTINGS_HOME_KEY, str(tmp_path / "settings"))
    token = grant.write_headless_em_grant("sess-1", "codex")
    env = {"COORDINATOR_SESSION_ID": "sess-1", grant.HEADLESS_EM_TOKEN_ENV: token}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)
    return env


def _no_args(tmp_path) -> dict[str, str]:
    return {"ask": "build the thing", "ask_source": "pm"}


def test_empty_params_load_the_canonical_file_under_the_repo(params, tmp_path: Path, seen) -> None:
    canonical = tmp_path / ".coordinator-local" / "em-submit.json"
    canonical.parent.mkdir()
    canonical.write_text(json.dumps({**params, "fire": False}), encoding="utf-8")
    result = op._engine_ask_submit({}, repo_root=tmp_path)
    assert result["run_id"] == "run-abc123"
    assert seen[0]["tool_input"]["args"] == {"ask": "build the thing", "source": "pm"}


@pytest.fixture
def vibe_submit(tmp_path, monkeypatch):
    import psutil

    from coordinator_core.session import core

    submitter, foreign = (tmp_path / name for name in ("submitter checkout", "foreign checkout"))
    for root, ask in ((submitter, "Update the submitter's changelog."), (foreign, "Foreign staging sentinel.")):
        root.mkdir()
        git_setup.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
        staged = root / op.CANONICAL_PARAMS_PATH
        staged.parent.mkdir()
        staged.write_text(json.dumps({"ask": ask, "ask_source": "pm", "backend": "mistral"}), encoding="utf-8")

    raw = "native-vibe-submit"
    sid = core.canonical_session_env_value("VIBE_SESSION_ID", raw)
    home = tmp_path / "vibe home"
    logs = home / "logs" / "session"
    meta = logs / "unified" / sid / "meta.json"
    lock = logs / "active" / f"{sid}.lock.json"
    meta.parent.mkdir(parents=True)
    lock.parent.mkdir()
    meta.write_text(json.dumps({"session_id": sid, "origin_directory": str(submitter)}), encoding="utf-8")
    lock.write_text(json.dumps({"session_id": raw, "process_id": 701}), encoding="utf-8")
    monkeypatch.setenv("VIBE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_ENGINE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(foreign))
    monkeypatch.chdir(foreign)
    monkeypatch.setattr(authority, "caller_principal", _CALLER_PRINCIPAL)
    argv = ["vibe"]
    host = SimpleNamespace(pid=701, name=lambda: "vibe", cmdline=lambda: argv,
                           create_time=lambda: 123.0, is_running=lambda: True, parents=lambda: [])
    process = psutil.Process
    monkeypatch.setattr(psutil, "Process", lambda pid=None: host if pid == host.pid else process(pid))
    return submitter, foreign, sid, {"VIBE_SESSION_ID": raw}, meta, lock, argv


@pytest.mark.parametrize("session_start", [True, False], ids=["session-start", "adoption-only"])
def test_empty_vibe_submit_mints_and_fires_from_the_submitter_worktree(vibe_submit, monkeypatch, session_start):
    from coordinator_core.bash_guards import _heavy_command_class
    from coordinator_core.bash_guards._write_bump_session_start import write_session_start_record
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.session import core
    from coordinator_core.session.caller_env import bind_caller_env

    submitter, foreign, sid, env, meta, _, _ = vibe_submit
    if session_start:
        assert write_session_start_record(sid, str(submitter))
        # The SessionStart record wins even when the live binding has no Git root.
        meta.write_text(json.dumps({"session_id": sid, "origin_directory": str(submitter.parent)}), encoding="utf-8")
    spawned = []
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: Path(__file__).resolve().parents[3])
    monkeypatch.setattr(headless.shutil, "which", lambda command, **_: command)
    monkeypatch.setattr(_heavy_command_class, "admit_before_spawn_in_process",
                        lambda *args: SimpleNamespace(admitted=True))
    monkeypatch.setattr(headless, "_spawn_worker", lambda command, *, cwd, **kwargs:
                        spawned.append(Path(cwd)) or SimpleNamespace(pid=701, poll=lambda: 0))
    foreign_before = sorted(foreign.rglob("*"))
    with core.warm_served_request(), core.session_identity_override(sid), bind_caller_env(env):
        result = op._engine_ask_submit({}, foreign / ".git")

    assert "refused" not in result, result
    script = Path(result["script_path"]).resolve(strict=True)
    assert script.is_relative_to(submitter / "scratch" / "warp")
    text = script.read_text(encoding="utf-8")
    assert "Update the submitter\\'s changelog." in text
    assert "Foreign staging sentinel." not in text
    assert result["run_id"] in text
    assert "fire_error" not in result, result
    receipt = result["fire"]
    assert receipt["fire_id"] and receipt["caller_session_id"] == sid
    assert receipt["backend"] == "mistral"
    assert result["fire_params"]["executor"] == "headless"
    assert Path(receipt["script_path"]) == script
    assert receipt["run_id"] == result["run_id"]
    assert receipt["script_sha256"] == result["sha256"] == hashlib.sha256(script.read_bytes()).hexdigest()
    persisted = json.loads((Path(receipt["artifact_dir"]).parent.parent / f"{receipt['fire_id']}.json").read_text(encoding="utf-8"))
    assert persisted["caller_session_id"] == sid
    assert persisted["run_id"] == result["run_id"] and persisted["script_sha256"] == result["sha256"]
    assert spawned == [submitter]
    assert sorted(foreign.rglob("*")) == foreign_before


@pytest.mark.parametrize("case", ["no-git-root", "wrong-session", "headless", "worker", "parent", "stale-birth"])
def test_unverified_vibe_submit_never_reads_or_scaffolds_canonical_params(vibe_submit, monkeypatch, case):
    from coordinator_core.session import core, host_session_registry
    from coordinator_core.session.caller_env import bind_caller_env

    submitter, foreign, sid, env, meta, _, argv = vibe_submit
    # Start with an existing EM classification so an interactive check cannot short-circuit on role.
    assert host_session_registry.adopt_vibe_session(sid, env)["role"] == "em"
    if case == "no-git-root":
        meta.write_text(json.dumps({"session_id": sid, "origin_directory": str(submitter.parent)}), encoding="utf-8")
    elif case == "wrong-session":
        sid = core.canonical_session_env_value("VIBE_SESSION_ID", "another-session")
    elif case == "headless":
        argv.extend(["-p", "task"])
    elif case == "worker":
        env["COORDINATOR_AGENT_WORKER"] = "1"
    elif case == "parent":
        env["COORDINATOR_PARENT_SESSION_ID"] = "parent"
    elif case == "stale-birth":
        monkeypatch.setattr(core, "stable_pid_alive", lambda *args, **kwargs: False)

    def unexpected_read(*args):
        pytest.fail("unverified caller reached canonical staging")

    monkeypatch.setattr(op, "_canonical_params", unexpected_read)
    with core.warm_served_request(), core.session_identity_override(sid), bind_caller_env(env):
        result = op._engine_ask_submit({}, foreign / ".git")
    if case in ("worker", "parent"):
        assert result["refused"] == "bad-request" and "engine-fire-refused" in result["reason"]
        return
    assert result["refused"] == "gate-refused"
    assert ("launch binding" if case == "no-git-root" else "interactive Vibe EM") in result["reason"]


def test_default_vibe_submit_refuses_a_mismatching_staged_session(vibe_submit, monkeypatch):
    from coordinator_core.session import core, host_session_registry
    from coordinator_core.session.caller_env import bind_caller_env

    submitter, foreign, sid, env, *_ = vibe_submit
    staged = submitter / op.CANONICAL_PARAMS_PATH
    request = json.loads(staged.read_text(encoding="utf-8"))
    request["session_id"] = core.canonical_session_env_value("VIBE_SESSION_ID", "another-session")
    staged.write_text(json.dumps(request), encoding="utf-8")

    def unexpected_submit(*args, **kwargs):
        pytest.fail("a mismatching staged session reached the mint and fire door")

    monkeypatch.setattr(gates, "submit_ask", unexpected_submit)
    with core.warm_served_request(), core.session_identity_override(sid), bind_caller_env(env):
        result = _dispatch({}, worktree=foreign)

    assert result["refused"] == "gate-refused"
    assert result["reason"] == "The staged session must match the interactive Vibe EM."
    assert result["fire_state"] == "refused" and result["reason"] in result["next_action"]
    assert host_session_registry.lookup(sid)["role"] == "em"


def test_explicit_vibe_submit_preserves_destination_and_fills_caller_with_backend(vibe_submit, seen):
    from coordinator_core.session import core
    from coordinator_core.session.caller_env import bind_caller_env

    submitter, foreign, sid, env, *_ = vibe_submit
    with core.warm_served_request(), core.session_identity_override(sid), bind_caller_env(env):
        result = op._engine_ask_submit({
            "ask": "Explicit destination.", "ask_source": "pm", "session_id": sid,
            "backend": "mistral", "fire": False, "repo": str(foreign), "cwd": str(submitter),
        }, foreign / ".git")
    assert result["run_id"] == "run-abc123", result
    assert result["fire_params"]["backend"] == "mistral"
    assert seen[0]["cwd"] == str(submitter)
    assert seen[0]["tool_input"]["args"]["repo"] == str(foreign)


@pytest.mark.parametrize("body", [None, "[1]", "not json"])
def test_empty_params_with_a_missing_or_non_object_file_name_the_path(tmp_path: Path, seen, body) -> None:
    if body is not None:
        (tmp_path / ".coordinator-local").mkdir()
        (tmp_path / ".coordinator-local" / "em-submit.json").write_text(body, encoding="utf-8")
    result = op._engine_ask_submit({}, repo_root=tmp_path)
    assert result["refused"] == "bad-request" and ".coordinator-local/em-submit.json" in result["reason"]
    assert seen == []


def test_missing_canonical_file_is_scaffolded_and_the_next_call_reads_it(params, tmp_path: Path, seen) -> None:
    canonical = tmp_path / ".coordinator-local" / "em-submit.json"
    first = op._engine_ask_submit({}, repo_root=tmp_path)
    assert first["refused"] == "bad-request" and "No ask staged" in first["reason"] and "unreadable" not in first["reason"]
    assert "same command again" in first["reason"]
    assert json.loads(canonical.read_text(encoding="utf-8")) == {
        "ask": "", "ask_source": "pm", "em_context": "", "session_id": "sess-1", "cwd": str(tmp_path)}
    assert "em_context" in first["reason"]
    assert seen == []
    canonical.write_text(json.dumps({**params, "fire": False}), encoding="utf-8")
    assert op._engine_ask_submit({}, repo_root=tmp_path)["run_id"] == "run-abc123"


def test_scaffold_stages_the_callers_session_and_a_staged_ask_submits_cold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen) -> None:
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("thread-9", "em", {"CODEX_THREAD_ID": "thread-9", "COORDINATOR_AGENT_VENDOR": "codex"}))
    canonical = tmp_path / ".coordinator-local" / "em-submit.json"
    op._engine_ask_submit({}, repo_root=tmp_path)
    staged = json.loads(canonical.read_text(encoding="utf-8"))
    assert staged["session_id"] == "thread-9" and staged["caller"] == "codex-em"
    canonical.write_text(json.dumps({**staged, "ask": "build the thing", "fire": False}), encoding="utf-8")
    got = []
    monkeypatch.setattr(gates, "submit_ask", lambda **kw: got.append(kw) or {"refused": "no-run", "reason": "x"})
    op._engine_ask_submit({}, repo_root=tmp_path)
    assert (got[0]["session_id"], got[0]["caller"], got[0]["cwd"]) == ("thread-9", "codex-em", str(tmp_path))


def test_scaffold_stages_no_session_when_the_caller_resolves_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("", "unknown", {}))
    op._engine_ask_submit({}, repo_root=tmp_path)
    staged = json.loads((tmp_path / ".coordinator-local" / "em-submit.json").read_text(encoding="utf-8"))
    assert staged == {"ask": "", "ask_source": "pm", "em_context": ""}


def test_existing_canonical_file_is_never_overwritten_by_the_scaffold(tmp_path: Path, seen) -> None:
    canonical = tmp_path / ".coordinator-local" / "em-submit.json"
    canonical.parent.mkdir()
    canonical.write_text("[1]", encoding="utf-8")
    result = op._engine_ask_submit({}, repo_root=tmp_path)
    assert "must hold a JSON object" in result["reason"] and canonical.read_text(encoding="utf-8") == "[1]"


def test_explicit_params_ignore_the_canonical_file(params, tmp_path: Path, seen) -> None:
    (tmp_path / ".coordinator-local").mkdir()
    (tmp_path / ".coordinator-local" / "em-submit.json").write_text('{"ask": "other"}', encoding="utf-8")
    op._engine_ask_submit({**params, "fire": False}, repo_root=tmp_path)
    assert seen[0]["tool_input"]["args"]["ask"] == "build the thing"


def test_grant_bound_env_supplies_identity_when_params_omit_it(tmp_path: Path, launcher_env, seen) -> None:
    result = op._engine_ask_submit(_no_args(tmp_path), repo_root=tmp_path)
    assert "refused" not in result
    assert seen[0]["session_id"] == "sess-1" and seen[0]["cwd"] == str(tmp_path)


def test_grant_bound_env_names_the_caller_by_granted_family(tmp_path: Path, launcher_env, monkeypatch: pytest.MonkeyPatch) -> None:
    got = []
    monkeypatch.setattr(gates, "submit_ask", lambda **kw: got.append(kw) or {"refused": "no-run", "reason": "x"})
    op._engine_ask_submit(_no_args(tmp_path), repo_root=tmp_path)
    assert got[0]["caller"] == "codex-em" and got[0]["session_id"] == "sess-1"


@pytest.mark.parametrize("token", [None, "wrong-token"])
def test_env_session_without_a_binding_token_is_refused(tmp_path: Path, launcher_env, seen, token) -> None:
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV

    if token is None:
        del launcher_env[HEADLESS_EM_TOKEN_ENV]
    else:
        launcher_env[HEADLESS_EM_TOKEN_ENV] = token
    result = op._engine_ask_submit(_no_args(tmp_path), repo_root=tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_env_session_the_grant_binds_to_another_session_is_refused(tmp_path: Path, launcher_env, seen) -> None:
    launcher_env["COORDINATOR_SESSION_ID"] = "sess-other"
    result = op._engine_ask_submit(_no_args(tmp_path), repo_root=tmp_path)
    assert result["routing_status"] == "routing-unresolved"


def test_explicit_session_id_is_never_replaced_by_the_env(tmp_path: Path, launcher_env, monkeypatch: pytest.MonkeyPatch) -> None:
    got = []
    monkeypatch.setattr(gates, "submit_ask", lambda **kw: got.append(kw) or {"refused": "no-run", "reason": "x"})
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": "sess-explicit", "caller": "me", "backend": "codex", "cwd": str(tmp_path)})
    assert result["routing_status"] == "routing-unresolved" and got == []


def test_documented_payload_without_cwd_defaults_to_the_repo_root(tmp_path: Path, seen) -> None:
    documented = {"ask": "build the thing", "ask_source": "pm", "session_id": "sess-1", "caller": "codex-em", "fire": False}
    for root in (tmp_path, tmp_path / ".git"):
        seen.clear()
        result = op._engine_ask_submit(dict(documented), repo_root=root)
        assert "refused" not in result, result
        assert seen[0]["cwd"] == str(tmp_path)


def test_a_missing_cwd_is_still_refused_when_the_op_has_no_repo_root(seen) -> None:
    result = op._engine_ask_submit(
        {"ask": "x", "ask_source": "pm", "session_id": "sess-1", "caller": "codex-em", "fire": False})
    assert result["refused"] == "bad-request" and "cwd" in result["reason"] and seen == []


@pytest.mark.parametrize("answer", [None, {}, {"run_id": "r1"}, {"script_path": "x"}])
def test_incomplete_submit_result_is_not_success(params, monkeypatch: pytest.MonkeyPatch, answer) -> None:
    monkeypatch.setattr(gates, "submit_ask", lambda **kw: answer)
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda *a, **k: pytest.fail("fired an incomplete submission"),
    )
    assert op._engine_ask_submit({**params, "fire": True})["refused"] == "no-run"


@pytest.mark.parametrize(("actual_sid", "role", "supplied"), [
    ("thread", "em", True), ("different", "em", False),
    ("thread", "unknown", False), ("thread", "worker", False),
])
def test_native_codex_submit_identity(tmp_path, monkeypatch, actual_sid, role, supplied):
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session.caller_env import bind_caller_env

    env = {"CODEX_THREAD_ID": "thread"}
    monkeypatch.setattr(authority, "caller_principal",
                        lambda cwd: authority.Principal(actual_sid, role, env))
    with bind_caller_env(env):
        params = op._with_bound_identity({}, tmp_path)
    assert params == ({"session_id": "thread", "caller": "codex-em", "cwd": str(tmp_path)} if supplied else {})


def test_submit_correlates_launcher_and_live_native_em(tmp_path, launcher_env, seen, monkeypatch):
    import os
    import uuid

    import psutil
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant
    from coordinator_core.session import host_session_registry

    native = str(uuid.uuid4())
    launcher_env["CODEX_THREAD_ID"] = native
    process = psutil.Process(os.getpid())
    observed = dict(native_session_id=native, launcher_session_id="sess-1", pid=process.pid,
                    start_epoch=int(process.create_time()), cwd=str(tmp_path.resolve()))
    row = dict(session_id=native, pid=process.pid, start_epoch=observed["start_epoch"],
               cwd=str(tmp_path), role="em", provider="codex")
    monkeypatch.setattr(host_session_registry, "lookup", lambda thread: row if thread == native else None)
    assert grant.observe_codex_registration(launcher_env, native, process.pid, str(tmp_path))

    params = {**_no_args(tmp_path), "fire": False}
    assert op._engine_ask_submit(params, tmp_path)["launch_observation"] == observed
    row["start_epoch"] -= 1
    assert "launch_observation" not in op._engine_ask_submit(params, tmp_path)


@pytest.mark.parametrize("changed", [None, "run_id", "script_sha256"])
def test_default_fire_preserves_handle_and_reports_conflicting_identity(params, seen, monkeypatch, changed):
    from coordinator_core.invoke.__main__ import _dispatch_argv

    from coordinator_core.testing.tmp_git_repo import init_tmp_git_repo

    init_tmp_git_repo(Path(params["cwd"]))
    calls = []

    def fire(request, repo_root):
        receipt = {"fire_id": "b" * 32, "run_id": request["run_id"], "script_sha256": request["expected"]}
        if changed:
            receipt[changed] = "other"
        calls.append(receipt)
        return receipt

    monkeypatch.setattr("coordinator_core.ops.workflow_fire.op._workflow_fire", fire)
    stdout, _, code = _dispatch_argv([OP, json.dumps(params)], params["cwd"], allow_warm=False)
    assert "result" in json.loads(stdout), stdout
    result = json.loads(stdout)["result"]
    assert calls == [result["fire"]]
    assert result["run_id"] == "run-abc123"
    if changed:
        assert changed in result["fire_error"]
    else:
        assert "fire_error" not in result
    assert code == int(bool(changed))


def test_after_run_is_accepted_and_a_queued_answer_is_returned_without_firing(params, monkeypatch: pytest.MonkeyPatch) -> None:
    payloads: list[dict] = []
    fired: list = []
    blockers = [{"kind": "run_end", "ref": "run-live"}]
    assert "after_run" in op._KNOWN_KEYS

    def evaluate(payload):
        payloads.append(payload)
        envelope = rewrite_input("PreToolUse", {"scriptPath": "/x/spooled.mjs"}, "QUEUED as sp1 behind run-live")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        envelope["hookSpecificOutput"]["queued"] = {"spool_id": "sp1", "blockers": blockers}
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.op._workflow_fire", lambda *a: fired.append(a))
    result = _dispatch({**params, "after_run": {"run_id": "run-live"}})
    assert result["queued"] is True and result["spool_id"] == "sp1" and result["blockers"] == blockers
    assert result["fire_state"] == "blocked"
    assert fired == []
    assert payloads[0]["tool_input"]["args"]["after_run"] == {"run_id": "run-live"}
    assert payloads[0]["queue_fire"] == {
        "backend": "codex", "executor": "headless", "notify_to": "sess-1", "em_family": "codex",
        "caller_session_id": "sess-1", "private_engine": None, "start": True,
        "headless_runner": True,
        "verified_em_route": {"version": 1, "session_id": "sess-1", "provider": "codex"},
    }


def test_a_native_route_queued_submission_is_not_a_headless_runner(params, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import native_route

    payloads: list[dict] = []
    monkeypatch.setattr(op, "_start_route", lambda *a: native_route.NativeRoute(native_route.NATIVE, "claude", "claude-code-env"))
    def evaluate(payload):
        payloads.append(payload)
        envelope = rewrite_input("PreToolUse", {"scriptPath": "/x/spooled.mjs"}, "QUEUED as sp1 behind run-live")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        envelope["hookSpecificOutput"]["queued"] = {"spool_id": "sp1", "blockers": []}
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)
    result = _dispatch({**params, "after_run": {"run_id": "run-live"}})
    assert result["queued"] is True
    assert payloads[0]["queue_fire"]["headless_runner"] is False


MUSE_SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def muse_em(monkeypatch: pytest.MonkeyPatch):
    """An interactive Muse EM whose registration classified `unknown` until `_adopt_interactive_muse` resolves it."""
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import host_session_registry

    env = {"MUSE_SESSION_ID": MUSE_SID}
    adopted = {"role": "em"}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(MUSE_SID, "unknown", env))
    monkeypatch.setattr(authority, "_adopt_interactive_muse", lambda c: c._replace(role=adopted["role"]), raising=False)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid, *a: {"session_id": sid, "provider": "muse"})
    return adopted


def test_muse_em_omitting_caller_and_backend_mints_a_run(tmp_path: Path, muse_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert "refused" not in result and result["run_id"] == "run-abc123"
    assert result["fire_params"]["backend"] == "muse" and result["fire_params"]["caller_session_id"] == MUSE_SID
    assert seen[0]["session_id"] == MUSE_SID


def test_muse_em_with_its_own_session_id_gets_caller_and_family(tmp_path: Path, muse_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": MUSE_SID, "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "muse"


def test_muse_family_is_unresolved_when_the_row_and_provider_env_name_none(tmp_path: Path, muse_em, seen, monkeypatch) -> None:
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(host_session_registry, "lookup", lambda *a: None)
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_muse_provider_env_names_the_family_when_the_row_names_none(tmp_path: Path, muse_em, seen, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import host_session_registry

    env = {"MUSE_SESSION_ID": MUSE_SID, "COORDINATOR_AGENT_PROVIDER": "muse"}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(MUSE_SID, "unknown", env))
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a: None)
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "muse"


def test_muse_identity_is_not_filled_for_another_sessions_claim(tmp_path: Path, muse_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": "another-session", "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_muse_caller_the_adoption_refuses_stays_unresolved(tmp_path: Path, muse_em, seen) -> None:
    muse_em["role"] = "unknown"
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert "verified session and provider" in result["reason"]
    assert seen == []


GROK_SID = "99999999-8888-7777-6666-555555555555"


@pytest.fixture
def grok_em(monkeypatch: pytest.MonkeyPatch):
    """An interactive Grok EM whose registration classified `unknown` until `_adopt_interactive_grok` resolves it."""
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import host_session_registry

    state = {"env": {"GROK_SESSION_ID": GROK_SID}, "role": "em"}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: state["env"])
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(GROK_SID, "unknown", state["env"]))
    monkeypatch.setattr(authority, "_adopt_interactive_grok", lambda c: c._replace(role=state["role"]))
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a: None)
    return state


def test_grok_em_omitting_session_and_caller_resolves_grok_em(tmp_path: Path, grok_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert "refused" not in result
    assert result["fire_params"]["backend"] == "grok" and result["fire_params"]["caller_session_id"] == GROK_SID
    assert seen[0]["session_id"] == GROK_SID


def test_grok_em_with_its_own_session_id_omitting_caller_resolves_grok_em(tmp_path: Path, grok_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": GROK_SID, "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "grok"
    assert op._with_bound_identity({"session_id": GROK_SID}, tmp_path)["caller"] == "grok-em"
    assert op._with_bound_identity({}, tmp_path)["caller"] == "grok-em"


def test_grok_session_env_naming_another_session_does_not_resolve(tmp_path: Path, grok_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": "another-session", "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_grok_adoption_refusal_stays_unresolved(tmp_path: Path, grok_em, seen) -> None:
    grok_em["role"] = "unknown"
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


VENDOR_SID = "22222222-3333-4444-5555-666666666666"


@pytest.fixture
def vendor_em(monkeypatch: pytest.MonkeyPatch):
    """An authenticated EM session whose carrier env names its vendor (the Mistral Vibe EM shape)."""
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import host_session_registry

    state = {"role": "em", "vendor": "mistral", "row": None}
    carried = {"COORDINATOR_AGENT_SESSION": VENDOR_SID, "COORDINATOR_AGENT_VENDOR": state["vendor"]}

    def env() -> dict[str, str]:
        carried["COORDINATOR_AGENT_VENDOR"] = state["vendor"]
        return dict(carried)

    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", env)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(VENDOR_SID, state["role"], env()))
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a: state["row"])
    return state


def test_vendor_em_own_session_id_omitting_caller_and_backend_mints_a_run(tmp_path: Path, vendor_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": VENDOR_SID, "fire": False}, tmp_path)
    assert "refused" not in result and result["run_id"] == "run-abc123"
    assert result["fire_params"]["backend"] == "mistral" and result["fire_params"]["caller_session_id"] == VENDOR_SID
    assert seen[0]["session_id"] == VENDOR_SID


def test_vendor_em_omitting_session_and_caller_resolves_the_vendor_family(tmp_path: Path, vendor_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "mistral"
    assert result["fire_params"]["caller_session_id"] == VENDOR_SID
    assert seen[0]["session_id"] == VENDOR_SID


def test_unknown_vendor_still_gets_the_identity_refusal(tmp_path: Path, vendor_em, seen) -> None:
    vendor_em["vendor"] = "gemini"
    vendor_em["row"] = {"session_id": VENDOR_SID, "provider": "mistral", "role": "em"}
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": VENDOR_SID, "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_unauthenticated_session_still_gets_the_identity_refusal(tmp_path: Path, vendor_em, seen) -> None:
    vendor_em["role"] = "unknown"
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": VENDOR_SID, "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_vendor_identity_is_not_filled_for_another_sessions_claim(tmp_path: Path, vendor_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": "another-session", "fire": False}, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_registry_provider_names_the_family_when_no_vendor_is_carried(tmp_path: Path, vendor_em, seen) -> None:
    vendor_em["vendor"] = ""
    vendor_em["row"] = {"session_id": VENDOR_SID, "provider": "mistral", "role": "em"}
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": VENDOR_SID, "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "mistral"


@pytest.fixture
def registered_codex_em(monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.session import host_session_registry

    row = {"session_id": VENDOR_SID, "provider": "codex", "role": "em"}
    monkeypatch.setattr(authority, "caller_principal", _CALLER_PRINCIPAL)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: row if sid == VENDOR_SID else None)
    return row


@pytest.mark.parametrize("with_backend", [False, True])
def test_authenticated_codex_em_omitting_caller_binds_codex_em(
    tmp_path: Path, registered_codex_em, seen, with_backend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.session import core
    from coordinator_core.session.caller_env import bind_caller_env

    submit_ask = gates.submit_ask
    callers = []

    def capture_caller(**kwargs):
        callers.append(kwargs["caller"])
        return submit_ask(**kwargs)

    monkeypatch.setattr(gates, "submit_ask", capture_caller)
    args = {**_no_args(tmp_path), "session_id": VENDOR_SID, "fire": False}
    if with_backend:
        args["backend"] = "codex"
    with core.warm_served_request(), core.session_identity_override(VENDOR_SID), bind_caller_env({"CODEX_SESSION_ID": VENDOR_SID}):
        result = op._engine_ask_submit(args, tmp_path)
    assert result["run_id"] == "run-abc123" and result["fire_params"]["backend"] == "codex"
    assert callers == ["codex-em"]
    assert seen[0]["session_id"] == VENDOR_SID


@pytest.mark.parametrize("with_backend", [False, True])
@pytest.mark.parametrize(
    ("role", "session_id", "carried_sid"),
    [
        ("unknown", VENDOR_SID, VENDOR_SID),
        ("em", "another-session", VENDOR_SID),
        ("em", VENDOR_SID, None),
    ],
)
def test_codex_caller_binding_refuses_unverified_session(
    tmp_path: Path, registered_codex_em, seen, with_backend, role, session_id, carried_sid,
) -> None:
    from coordinator_core.session import core
    from coordinator_core.session.caller_env import bind_caller_env

    registered_codex_em["role"] = role
    args = {**_no_args(tmp_path), "session_id": session_id}
    if with_backend:
        args["backend"] = "codex"
    with core.warm_served_request(), core.session_identity_override(carried_sid), bind_caller_env({"CODEX_SESSION_ID": VENDOR_SID}):
        result = op._engine_ask_submit(args, tmp_path)
    assert result["routing_status"] == "routing-unresolved"
    assert "run_id" not in result and "fire" not in result
    assert result["fire_id"] is None and result["fire_state"] == "refused"
    assert seen == []


def test_explicit_caller_is_never_replaced_by_the_vendor(tmp_path: Path, vendor_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": VENDOR_SID, "caller": "grok-em", "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "mistral"


def test_missing_caller_refusal_names_the_family_em_value(params, seen, session_family) -> None:
    session_family["family"] = None
    del params["caller"]
    result = _dispatch(params)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_several_missing_identity_fields_are_named_in_one_refusal(params, seen, session_family) -> None:
    session_family["family"] = None
    del params["session_id"], params["caller"]
    result = _dispatch(params)
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def test_the_gate_names_every_missing_required_field_at_once(tmp_path: Path) -> None:
    reply = gates.submit_ask(ask="x", ask_source="pm", evaluate=lambda payload: pytest.fail("gates ran"))
    assert reply["refused"] == "bad-request"
    assert all(name in reply["reason"] for name in ("session_id", "caller", "cwd"))
    assert gates.submit_ask(ask="x", ask_source="pm", session_id="s", cwd=str(tmp_path))["reason"] == "caller is required."


def test_xs_empty_writes_refused_at_submit_not_at_the_fire(tmp_path: Path) -> None:
    """An XS sizing with no footprint refuses at SUBMIT with the fire gate's own
    message, so no fire burns on it (peer ruling lo-10, 2026-12-02); a named
    footprint passes the early leg to the shared gates, and an unreadable sizing
    leaves the fire gate as the backstop."""
    sizing_rel = "state/sizings/2026-12-02-xs-probe.yaml"
    sizing = tmp_path / sizing_rel
    sizing.parent.mkdir(parents=True)
    sizing.write_text("estimate:\n  tshirt: XS\n", encoding="utf-8")
    base = {"sizing": sizing_rel, "repo": str(tmp_path), "session_id": "sid",
            "caller": "mistral-em", "backend": "mistral", "fire": False}
    early = op._xs_writes_early_refusal({**base, "writes": []}, tmp_path)
    assert early is not None and "XS needs `writes`" in early
    assert op._xs_writes_early_refusal({**base, "writes": ["coordinator_core/a.py"]}, tmp_path) is None
    missing = {**base, "sizing": "state/sizings/none.yaml"}
    assert op._xs_writes_early_refusal({**missing, "writes": []}, tmp_path) is None


CLAUDE_SID = "aaaaaaaa-1111-2222-3333-444444444444"


@pytest.fixture
def claude_em(monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.ops.workflow_fire import authority

    state = {"env": {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": CLAUDE_SID}, "role": "em"}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: state["env"])
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(CLAUDE_SID, state["role"], state["env"]))
    return state


def test_claude_em_with_its_own_session_id_omitting_caller_resolves_claude_em(tmp_path: Path, claude_em, seen) -> None:
    result = op._engine_ask_submit({**_no_args(tmp_path), "session_id": CLAUDE_SID, "fire": False}, tmp_path)
    assert "refused" not in result and result["fire_params"]["backend"] == "claude"
    assert op._with_bound_identity({"session_id": CLAUDE_SID}, tmp_path)["caller"] == "claude-em"


def test_claude_em_naming_another_session_or_not_an_em_stays_unresolved(tmp_path: Path, claude_em, seen) -> None:
    other = op._engine_ask_submit({**_no_args(tmp_path), "session_id": "another-session", "fire": False}, tmp_path)
    assert other["routing_status"] == "routing-unresolved"
    claude_em["role"] = "worker"
    worker = op._engine_ask_submit({**_no_args(tmp_path), "session_id": CLAUDE_SID, "fire": False}, tmp_path)
    assert worker["routing_status"] == "routing-unresolved"
    claude_em["role"] = "em"
    claude_em["env"] = {**claude_em["env"], "COORDINATOR_PARENT_SESSION_ID": "parent"}
    child = op._engine_ask_submit({**_no_args(tmp_path), "session_id": CLAUDE_SID, "fire": False}, tmp_path)
    assert child["refused"] == "bad-request" and "caller" in child["reason"]
    assert seen == []


def _git(root: Path, *args: str) -> None:
    import subprocess

    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def dirty_repo(tmp_path: Path) -> Path:
    """A git repo whose worktree holds a dirty draft, a dirty co-tenant file, a clean file, and a minted run.json."""
    _git(tmp_path, "init", "-q")
    for rel in ("src/draft.py", "src/cotenant.py", "src/clean.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("base\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "src/draft.py").write_text("base\ndraft line\n", encoding="utf-8")
    (tmp_path / "src/cotenant.py").write_text("base\nother session\n", encoding="utf-8")
    run_json = tmp_path / "state/warp/run-abc123/run.json"
    run_json.parent.mkdir(parents=True)
    run_json.write_text("{}\n", encoding="utf-8")
    return tmp_path


def _adopted(root: Path) -> dict:
    return json.loads((root / "state/warp/run-abc123/run.json").read_text(encoding="utf-8")).get("adopted_draft", {})


def test_an_ask_naming_an_existing_draft_records_only_that_dirty_path(dirty_repo, params, seen) -> None:
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    params["ask"] = "preserve and complete the existing draft in src/draft.py"
    result = _dispatch({**params, "fire": False})
    assert result["run_id"] == "run-abc123"
    assert _adopted(dirty_repo) == {"src/draft.py": blob_sha((dirty_repo / "src/draft.py").read_bytes())}


def test_an_ask_naming_a_clean_file_or_no_path_records_nothing(dirty_repo, params, seen) -> None:
    params["ask"] = "tidy src/clean.py and the rest"
    _dispatch({**params, "fire": False})
    assert _adopted(dirty_repo) == {}
    params["ask"] = "preserve and complete the existing draft"
    _dispatch({**params, "fire": False})
    assert _adopted(dirty_repo) == {}


def test_an_ask_naming_a_plan_adopts_the_dirty_paths_of_its_writes(dirty_repo, params, seen) -> None:
    plan = dirty_repo / "docs/plans/p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("- id: C1\n  writes: [src/draft.py, src/clean.py]\n", encoding="utf-8")
    params["ask"] = "continue docs/plans/p.md"
    _dispatch({**params, "fire": False})
    assert set(_adopted(dirty_repo)) == {"src/draft.py", "docs/plans/p.md"}


def test_a_missing_run_record_leaves_the_submit_whole(dirty_repo, params, seen) -> None:
    (dirty_repo / "state/warp/run-abc123/run.json").unlink()
    params["ask"] = "finish src/draft.py"
    result = _dispatch({**params, "fire": False})
    assert result["run_id"] == "run-abc123" and "refused" not in result
    assert not (dirty_repo / "state/warp/run-abc123/run.json").exists()


def test_the_adoption_costs_one_batched_status_not_one_spawn_per_path(dirty_repo, params, seen, monkeypatch) -> None:
    from coordinator_core.git import run as git_run

    calls: list = []
    real = git_run.run_git
    monkeypatch.setattr(git_run, "run_git", lambda args, **kw: (calls.append(list(args)), real(args, **kw))[1])
    params["ask"] = "finish src/draft.py src/cotenant.py src/clean.py"
    _dispatch({**params, "fire": False})
    assert set(_adopted(dirty_repo)) == {"src/draft.py", "src/cotenant.py"}
    assert [c for c in calls if "hash-object" in c] == []
    assert len([c for c in calls if "status" in c]) <= 1


def test_a_failed_adoption_record_warns_on_stderr_and_leaves_the_submit_whole(dirty_repo, params, seen, monkeypatch, capsys) -> None:
    from coordinator_core.ops.dispatch_emit import adopted_draft

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(adopted_draft, "record_adoption", boom)
    params["ask"] = "finish src/draft.py"
    result = _dispatch({**params, "fire": False})
    assert result["run_id"] == "run-abc123" and "refused" not in result
    assert "adopted-draft record skipped: RuntimeError: disk full" in capsys.readouterr().err
    assert _adopted(dirty_repo) == {}


AGY_SID = "bbbbbbbb-1111-2222-3333-444444444444"


def test_agy_em_resolves_caller_and_backend_from_authenticated_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen, session_family
) -> None:
    from coordinator_core.ops.dispatch_emit.em_family import em_family
    from coordinator_core.session import core

    env = {"ANTIGRAVITY_CONVERSATION_ID": AGY_SID, "COORDINATOR_SESSION_ID": AGY_SID}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.authority.caller_principal",
        lambda *a, **kw: authority.Principal(AGY_SID, "em", env),
    )
    assert em_family(tmp_path) == "agy"
    session_family["family"] = "agy"
    calls = []
    monkeypatch.setattr(
        "coordinator_core.ops.workflow_fire.op._workflow_fire",
        lambda p, repo_root=None: calls.append(p) or {"fire_id": "f-agy"},
    )
    with core.warm_served_request():
        result = op._engine_ask_submit({"ask": "ship agy parity", "ask_source": "pm"}, repo_root=tmp_path)
    assert result["run_id"] == "run-abc123"
    assert calls and calls[0]["backend"] == "agy"
    scaffold = op._prepared_scaffold(tmp_path)
    assert scaffold["session_id"] == AGY_SID and scaffold["caller"] == "agy-em"


def test_headless_em_grant_binds_identity_when_child_session_id_passed_without_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen, session_family
) -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant

    env_sid = "aaaaaaaa-1111-4222-8333-444444444444"
    child_sid = "bbbbbbbb-2222-4333-8444-555555555555"
    monkeypatch.setenv(grant.SETTINGS_HOME_KEY, str(tmp_path / "settings"))
    token = grant.write_headless_em_grant(env_sid, "agy")
    env = {"COORDINATOR_SESSION_ID": env_sid, grant.HEADLESS_EM_TOKEN_ENV: token}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)
    monkeypatch.setattr(authority, "caller_principal", lambda *a, **kw: authority.Principal(env_sid, "unknown", env))
    session_family["family"] = "agy"

    result = op._engine_ask_submit(
        {"ask": "ship agy fix", "ask_source": "pm", "session_id": child_sid, "fire": False},
        repo_root=tmp_path,
    )
    assert "refused" not in result, result
    assert result["fire_params"]["backend"] == "agy"
    assert result["fire_params"]["caller_session_id"] == env_sid
    assert seen[0]["session_id"] == env_sid
    assert seen[0]["cwd"] == str(tmp_path)


def test_explicit_caller_with_child_session_id_is_not_replaced_by_headless_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant

    env_sid = "aaaaaaaa-1111-4222-8333-444444444444"
    monkeypatch.setenv(grant.SETTINGS_HOME_KEY, str(tmp_path / "settings"))
    token = grant.write_headless_em_grant(env_sid, "agy")
    env = {"COORDINATOR_SESSION_ID": env_sid, grant.HEADLESS_EM_TOKEN_ENV: token}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)

    bound = op._with_bound_identity({"session_id": "child-conv-uuid", "caller": "me"}, tmp_path)
    assert bound["session_id"] == "child-conv-uuid"
    assert bound["caller"] == "me"


@pytest.mark.parametrize("token", [None, "tampered-token"])
def test_child_session_id_without_caller_and_invalid_headless_grant_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen, token
) -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant

    env_sid = "aaaaaaaa-1111-4222-8333-444444444444"
    monkeypatch.setenv(grant.SETTINGS_HOME_KEY, str(tmp_path / "settings"))
    grant.write_headless_em_grant(env_sid, "agy")
    env = {"COORDINATOR_SESSION_ID": env_sid}
    if token is not None:
        env[grant.HEADLESS_EM_TOKEN_ENV] = token
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: env)
    monkeypatch.setattr(authority, "caller_principal", lambda *a, **kw: authority.Principal(env_sid, "unknown", env))

    bound = op._with_bound_identity({"session_id": "child-conv-uuid"}, tmp_path)
    assert bound["session_id"] == "child-conv-uuid"
    assert "caller" not in bound

    result = op._engine_ask_submit(
        {"ask": "ship agy fix", "ask_source": "pm", "session_id": "child-conv-uuid", "fire": False},
        repo_root=tmp_path,
    )
    assert result["routing_status"] == "routing-unresolved"
    assert seen == []


def _write_sizing(root: Path, rel: str, tshirt: str) -> None:
    """A recorded sizing of the given estimate under `root`."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"estimate:\n  tshirt: {tshirt}\nstatus: sized\n", encoding="utf-8")


def test_stop_after_plan_on_an_xs_sizing_is_refused_at_submit_before_the_gates(params, seen, tmp_path: Path) -> None:
    del params["ask"], params["ask_source"]
    _write_sizing(tmp_path, "state/sizings/xs.yaml", "XS")
    params.update(sizing="state/sizings/xs.yaml", stop_after="plan", writes=["a.py"], fire=False)
    result = _dispatch(params)
    assert result["refused"] == "gate-refused" and "recorded XS" in result["reason"]
    assert seen == []
    assert not (tmp_path / "state" / "warp").exists()


def test_stop_after_plan_on_an_m_sizing_and_the_clear_on_an_xs_sizing_pass_the_early_leg(tmp_path: Path) -> None:
    _write_sizing(tmp_path, "state/sizings/m.yaml", "M")
    _write_sizing(tmp_path, "state/sizings/xs.yaml", "XS")
    base = {"repo": str(tmp_path)}
    assert op._xs_stop_after_early_refusal({**base, "sizing": "state/sizings/m.yaml", "stop_after": "plan"}, tmp_path) is None
    assert op._xs_stop_after_early_refusal({**base, "sizing": "state/sizings/xs.yaml", "stop_after": "none"}, tmp_path) is None
    assert op._xs_stop_after_early_refusal({**base, "sizing": "state/sizings/xs.yaml"}, tmp_path) is None
    assert op._xs_stop_after_early_refusal({**base, "sizing": "state/sizings/xs.yaml", "stop_after": "plan"}, tmp_path)
    missing = {**base, "sizing": "state/sizings/none.yaml", "stop_after": "plan"}
    assert op._xs_stop_after_early_refusal(missing, tmp_path) is None


def test_stop_after_plan_on_a_resume_run_id_bound_to_an_xs_sizing_is_refused(tmp_path: Path) -> None:
    from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import HALTED_ID, SIZING_REL, _repo as halted_repo

    root = halted_repo(tmp_path)
    _write_sizing(root, SIZING_REL, "XS")
    params = {"resume_run_id": HALTED_ID, "repo": str(root), "stop_after": "plan"}
    assert "recorded XS" in (op._xs_stop_after_early_refusal(params, root) or "")
    assert op._xs_stop_after_early_refusal({**params, "stop_after": "none"}, root) is None
    _write_sizing(root, SIZING_REL, "M")
    assert op._xs_stop_after_early_refusal(params, root) is None
