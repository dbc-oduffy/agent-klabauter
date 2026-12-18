"""A Claude EM resolves the same caller identity through the warm dispatch seam as through a direct call.

Each case builds the `_env` / `_caller` wire objects the warm client stamps from a Claude EM environment,
folds them the way `warm.server` does, opens `per_request_state(warm_served=True)`, and compares what the
identity readers of workflow.fire (recover-owner), engine_ask.submit and dispatch.transfer_halted_run_owner
resolve against the same readers called cold in that environment.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.group_em import read_pass
from coordinator_core.ops.engine_ask_submit import _caller_family, _with_bound_identity
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.session import host_session_registry
from coordinator_core.warm import caller_context
from coordinator_core.warm.entry_seam import per_request_state
from coordinator_core.warm.env_forwarding import FORWARDING_SET, is_caller_prefixed

SESSION = "11111111-2222-4333-8444-555555555555"
CLAUDE_EM_ENV = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": SESSION}
_STRIPPED = {entry.name for entry in FORWARDING_SET} | {"CLAUDE_PID", "CODEX_SESSION_ID", "VIBE_SESSION_ID"}


@pytest.fixture(autouse=True)
def _registered_claude_em(monkeypatch: pytest.MonkeyPatch):
    for name in [n for n in os.environ if n in _STRIPPED or is_caller_prefixed(n)]:
        monkeypatch.delenv(name, raising=False)
    row = {"session_id": SESSION, "provider": "claude", "role": "em"}
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: dict(row) if sid == SESSION else None)
    monkeypatch.setattr(host_session_registry, "lookup_claude", lambda sid: dict(row) if sid == SESSION else None)


def _client_wire(env: dict) -> caller_context.CallerContext:
    """The `CallerContext` `warm.server._serve_line` builds from what `warm.client` stamps for `env`."""
    overrides = {k: v for k, v in env.items() if v and is_caller_prefixed(k)}
    for entry in FORWARDING_SET:
        if env.get(entry.name):
            overrides[entry.name] = env[entry.name]
    caller = caller_context.resolve_caller_context({"session_id": SESSION})
    return caller_context.merge_env_axis(caller, overrides or None)


def _resolve(root: Path) -> dict:
    identity = _with_bound_identity({}, root)
    principal = authority.caller_principal(str(root))
    return {
        "session_id": identity.get("session_id"),
        "provider": _caller_family(identity.get("caller")),
        "principal_session": principal.session_id,
        "principal_role": principal.role,
        "transfer_caller": read_pass.caller_session_id(),
        "submission_refusal": authority.require_submission_em(SESSION, str(root)),
    }


@pytest.fixture
def direct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    for key, value in CLAUDE_EM_ENV.items():
        monkeypatch.setenv(key, value)
    return _resolve(tmp_path)


def _dispatched(root: Path, isolated: bool) -> dict:
    caller = _client_wire(CLAUDE_EM_ENV)
    with per_request_state(env=caller.env, session_id=caller.session_id, settings_home=caller.settings_home,
                           caller_pid=caller.pid, warm_served=True, isolated=isolated):
        return _resolve(root)


def test_direct_call_resolves_the_claude_em(direct: dict) -> None:
    assert direct["session_id"] == SESSION
    assert direct["provider"] == "claude"
    assert direct["principal_role"] == "em"
    assert direct["transfer_caller"] == SESSION


@pytest.mark.parametrize("isolated", [True, False])
def test_recover_owner_identity_matches_direct(tmp_path: Path, direct: dict, isolated: bool) -> None:
    got = _dispatched(tmp_path, isolated)
    assert (got["session_id"], got["provider"]) == (direct["session_id"], direct["provider"])


@pytest.mark.parametrize("isolated", [True, False])
def test_engine_ask_submit_identity_matches_direct(tmp_path: Path, direct: dict, isolated: bool) -> None:
    got = _dispatched(tmp_path, isolated)
    assert (got["session_id"], got["provider"], got["principal_role"]) == (
        direct["session_id"], direct["provider"], direct["principal_role"])
    assert got["submission_refusal"] == direct["submission_refusal"] is None


@pytest.mark.parametrize("isolated", [True, False])
def test_transfer_halted_run_owner_caller_matches_direct(tmp_path: Path, direct: dict, isolated: bool) -> None:
    assert _dispatched(tmp_path, isolated)["transfer_caller"] == direct["transfer_caller"]


def test_transfer_caller_ignores_the_servers_own_session(tmp_path: Path, direct: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "99999999-8888-4777-8666-555555555555")
    assert _dispatched(tmp_path, False)["transfer_caller"] == direct["transfer_caller"]
