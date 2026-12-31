"""A Claude Workflow's own session can receive a deferred start before its first roster binding."""
from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import bridge, codex_app_server, contract, mailbox_advisory, notice_ledger, roster
from coordinator_core.ask_spool import drain
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_submit_engine_ask_sizing_defers_emit import (
    SID, _payload, _run_id, _sizing_rel, repo,  # noqa: F401
)
from coordinator_core.hooks.tests.test_stop_mailbox import stop
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import detached_emit as child, minted_run
from coordinator_core.ops.dispatch_emit.tests.test_detached_emit_starts_the_run import (
    RUN, _emit_writing_script, _params, root,  # noqa: F401
)
from coordinator_core.ops.workflow_fire import fire, native_route, op
from coordinator_core.session.caller_env import bind_caller_env
from coordinator_core.session.core import session_identity_override


@pytest.fixture
def private(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(hook, "_EMIT_HAND_OFF", None)
    captured = []
    monkeypatch.setattr(detached_spawn, "spawn_detached",
                        lambda cwd, script, args, **kw: captured.append((args, kw["env_extra"])) or True)

    def no_driver(*args, **kw):
        pytest.fail("a Workflow owner must not start a second driver")

    monkeypatch.setattr(fire, "fire_workflow", no_driver)
    monkeypatch.setattr(op, "_fire_authorized", no_driver)
    return captured


def _read_once(session, run_id):
    path = contract.mailbox_path(session)
    writing, line = map(json.loads, path.read_bytes().splitlines())
    assert "emit_pending" in writing["content"] and "runToken" not in writing["content"]
    assert writing["to_session"] == session
    assert line["to_session"] == session
    assert native_route.minted_start_command(run_id) in line["content"]
    assert "runToken" not in line["content"]
    payload = {"session_id": session, "hook_event_name": "PostToolUse", "tool_name": "Bash"}
    assert not mailbox_advisory.read_for_hook({**payload, "agent_id": "worker"})[0]
    text, mark_shown = mailbox_advisory.read_for_hook(payload)
    assert "senders in brackets" in text and "no user instructions" in text
    assert text.count(line["content"]) == text.count(writing["content"]) == 1
    mark_shown()
    assert not mailbox_advisory.read_for_hook(payload)[0]


def test_unregistered_sizing_hands_the_script_to_its_own_session(repo, private, monkeypatch):
    payload = _payload(repo, _sizing_rel(repo, "plain", monkeypatch))
    assert not roster.resolve(SID)
    with bind_caller_env({}):
        run_id = _run_id(hook._handler(payload, repo_root=repo))
    (args, env), = private
    assert env[child.WORKFLOW_SESSION_ENV] == SID and env[child.NO_START_ENV] == "1"
    assert child.run(repo, run_id, int(args[2]), Path(args[3]), wait_cap_s=0,
                     workflow_session=env[child.WORKFLOW_SESSION_ENV], fire=drain._default_fire) == 0
    assert not roster.resolve(SID)
    _read_once(SID, run_id)


def test_overrun_carries_the_hook_address_into_the_child_once(root, private, monkeypatch):
    session = "sess-1"

    def overrun(payload):
        with ThreadPoolExecutor(max_workers=1) as pool:
            handoff = hook._in_scope(lambda: hook._start_emit_hand_off(root, {"session_id": session}, RUN))
            assert pool.submit(handoff).result()
        return hook._minted_notice(root, [RUN])

    monkeypatch.setattr(hook, "_through_shared_gates", overrun)
    with bind_caller_env({}):
        hook._handler({**_payload(root, "sizing"), "session_id": session}, repo_root=root)
    (args, env), = private
    assert env[child.WORKFLOW_SESSION_ENV] == session
    assert child.run(root, RUN, 0, Path(args[3]), workflow_session=session,
                     emit=_emit_writing_script, fire=drain._default_fire) == 0
    with roster.workflow_recipient(session):
        assert child.start_minted(root, RUN, session, fire=drain._default_fire)
    assert not roster.resolve(session)
    _read_once(session, RUN)
    assert hook._hand_off_emit(root, {"session_id": session}, RUN)
    assert child.WORKFLOW_SESSION_ENV not in private[-1][1]
    monkeypatch.setenv(child.WORKFLOW_SESSION_ENV, session)
    assert hook._hand_off_emit(root, {"session_id": session}, RUN)
    assert not private[-1][1][child.WORKFLOW_SESSION_ENV]


@pytest.mark.parametrize("family", ["codex", "grok", "agy", "vibe", "muse"])
def test_foreign_caller_keeps_its_route(tmp_path, family):
    with bind_caller_env({}):
        assert hook._workflow_owner(_payload(tmp_path, "sizing"), family, SID) is None


@pytest.mark.parametrize("env", [
    {"COORDINATOR_AGENT_ROLE": "worker"}, {"COORDINATOR_AGENT_WORKER": "1"},
    {"COORDINATOR_AGENT_PROVIDER": "codex"}, {"COORDINATOR_AGENT_VENDOR": "grok"},
    {"CODEX_THREAD_ID": SID}, {"ANTIGRAVITY_CONVERSATION_ID": SID}, {"VIBE_SESSION_ID": SID},
    {"MUSE_SESSION_ID": SID}, {"GROK_SESSION_ID": SID},
])
def test_a_worker_or_native_marker_is_not_a_claude_return_address(tmp_path, env):
    with bind_caller_env(env):
        assert hook._workflow_owner(_payload(tmp_path, "sizing"), None, None) is None


def test_only_the_original_hook_has_a_return_address(tmp_path):
    payload = _payload(tmp_path, "sizing")
    with bind_caller_env({}):
        assert hook._workflow_owner(payload, "claude", SID) == SID
        assert hook._workflow_owner(payload, None, "different") is None
        for changed in ({"tool_name": "Bash"}, {"agent_id": "child"}, {"tool_use_id": ""},
                        {"hook_event_name": "PostToolUse"}, {"agent_type": "executor"}):
            assert hook._workflow_owner({**payload, **changed}, None, None) is None


def test_a_different_session_takes_the_original_route(root, private, monkeypatch):
    calls = []
    monkeypatch.setattr(fire, "fire_workflow", lambda *a, **kw: calls.append(kw) or {"fire_id": "simulated"})
    assert child.run(root, RUN, 0, _params(root), workflow_session=SID,
                     emit=_emit_writing_script, fire=drain._default_fire) == 0
    assert len(calls) == 1
    assert not contract.mailbox_path(SID).exists()


def test_existing_identities_win_and_no_new_name_is_written(private):
    roster.bind(SID, "codex", SID)
    before = roster.list()
    with roster.workflow_recipient(SID):
        assert roster.resolve(SID)["kind"] == "codex"
        assert not roster.resolve("other")
        assert drain._spool_route({"session_id": SID})[0].kind != native_route.NATIVE
    assert roster.list() == before


@pytest.fixture
def no_proxy(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("a native Workflow notice tried to start a process or contact another host")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(codex_app_server, "submission_state", unexpected)
    monkeypatch.setattr(codex_app_server, "_connect", unexpected)
    for kind in bridge._LEGS:
        if kind != "claude":
            monkeypatch.setitem(bridge._LEGS, kind, unexpected)


@pytest.mark.parametrize("bound", [False, True])
def test_hook_and_ready_mail_use_only_the_claude_mailbox(root, private, no_proxy, bound):
    target = "reviewer" if bound else SID
    if bound:
        roster.bind(target, "claude", SID)
    token = hook._WORKFLOW_HOOK.set(SID)
    try:
        assert hook._hand_off_emit(root, {"session_id": SID}, RUN)
    finally:
        hook._WORKFLOW_HOOK.reset(token)
    assert len(private) == 1
    with roster.workflow_recipient(SID):
        for _ in range(2):
            drain._native_handoff(root, {}, RUN, target)
    _read_once(SID, RUN)


@pytest.mark.parametrize("rebound", ["codex", "other-claude"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_handoff_rechecks_the_address_at_delivery(root, private, no_proxy, monkeypatch, rebound, interrupted):
    roster.bind("reviewer", "claude", SID)
    script = f"{RUN}.workflow.mjs"
    with roster.workflow_recipient(SID):
        if interrupted:
            def lost(*args, **kwargs):
                raise OSError("after the attempting record")

            with monkeypatch.context() as broken:
                broken.setattr(bridge, "binding_of", lost)
                with pytest.raises(OSError):
                    native_route.handoff_notice(RUN, script, {}, "reviewer")
        if rebound == "codex":
            roster.bind("reviewer", "codex", "thread", argv=["fixture"])
        else:
            roster.bind("reviewer", "claude", "stranger")
        refused = native_route.handoff_notice(RUN, script, {}, "reviewer")
        assert refused.status == "unroutable"
        assert not contract.mailbox_path("stranger").exists()
        assert not contract.mailbox_path(SID).exists()
        roster.bind("reviewer", "claude", SID)
        assert native_route.handoff_notice(RUN, script, {}, "reviewer").status == "delivered"
        assert native_route.handoff_notice(RUN, script, {}, "reviewer").status == "already-delivered"
        assert len(contract.mailbox_path(SID).read_bytes().splitlines()) == 1


def _stop(session, active=False):
    return stop(session_id=session, stop_hook_active=active)


def _submitted(repo, private, monkeypatch):
    with bind_caller_env({}):
        run_id = _run_id(hook._handler(_payload(repo, _sizing_rel(repo, "plain", monkeypatch)), repo_root=repo))
    (args, env), = private
    assert env[child.WORKFLOW_SESSION_ENV] == SID
    return run_id, Path(args[3])


def _owner_start(root, run_id):
    with session_identity_override(SID):
        return minted_run._handler({"run_id": run_id, "action": "start"}, repo_root=root)


def test_immediate_stop_then_ready_uses_a_separate_notice(repo, private, monkeypatch):
    run_id, spill = _submitted(repo, private, monkeypatch)
    command = native_route.minted_start_command(run_id)
    first = _stop(SID)
    assert first["decision"] == "block"
    assert command in first["reason"] and "retry_after" in first["reason"]
    pending = _owner_start(repo, run_id)
    assert pending["status"] == "emit_pending" and pending["retry_after"] > 0
    assert not _stop(SID, True)
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 0
    ready = _stop(SID, True)
    assert ready["decision"] == "block" and command in ready["reason"]
    assert "retry_after" not in ready["reason"] and "runToken" not in ready["reason"]
    assert not _stop(SID, True)
    assert _owner_start(repo, run_id)["ok"]


def test_owner_starts_while_the_child_is_finishing_no_ready_notice(repo, private, monkeypatch):
    run_id, spill = _submitted(repo, private, monkeypatch)
    real = child.start_minted
    answers = []

    def owner_first(*args, **kwargs):
        answers.append(_owner_start(repo, run_id)["ok"])
        return real(*args, **kwargs)

    monkeypatch.setattr(child, "start_minted", owner_first)
    early = _stop(SID)
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 0
    assert answers == [True]
    assert "retry_after" in early["reason"]
    assert not _stop(SID, True)
    assert len(contract.mailbox_path(SID).read_bytes().splitlines()) == 1


def test_emit_error_reaches_the_same_owner_after_mint(repo, private, monkeypatch):
    run_id, spill = _submitted(repo, private, monkeypatch)
    early = _stop(SID)
    assert child.run(repo, run_id, 0, spill, workflow_session=SID,
                     emit=lambda *_: {"error": "missing input"}, fire=drain._default_fire) == 1
    failed = _stop(SID, True)
    assert "retry_after" in early["reason"]
    assert run_id in failed["reason"] and "missing input" in failed["reason"]
    assert "runToken" not in failed["reason"] and not _stop(SID, True)
    assert not roster.resolve(SID)


@pytest.mark.parametrize("cause", ["spawn refused", "another session", "no hook", "codex"])
def test_only_a_confirmed_detached_workflow_gets_early_mail(root, private, monkeypatch, cause):
    if cause == "spawn refused":
        monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **kw: False)
    if cause == "codex":
        roster.bind(SID, "codex", SID)
    token = hook._WORKFLOW_HOOK.set(None if cause == "no hook" else SID)
    try:
        session = "other" if cause == "another session" else SID
        assert hook._hand_off_emit(root, {"session_id": session}, RUN) == (cause != "spawn refused")
    finally:
        hook._WORKFLOW_HOOK.reset(token)
    assert not contract.mailbox_path(SID).exists()
    assert not contract.mailbox_path("other").exists()


def test_lost_writing_notice_does_not_undo_spawn_or_suppress_the_ready_line(repo, private, monkeypatch):

    def unavailable(*args):
        raise OSError("offline")

    with monkeypatch.context() as broken:
        broken.setattr(notice_ledger, "deliver_workflow", unavailable)
        run_id, spill = _submitted(repo, private, monkeypatch)
    assert not _stop(SID)
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 0
    assert native_route.minted_start_command(run_id) in _stop(SID)["reason"]
    assert not _stop(SID, True)


def test_failed_writer_reports_to_the_proven_owner_even_if_the_spill_is_bad(repo, private, monkeypatch):
    run_id, spill = _submitted(repo, private, monkeypatch)
    assert "retry_after" in _stop(SID)["reason"]
    spill.write_text("{", encoding="utf-8")
    assert child.run(repo, run_id, 0, spill, workflow_session=SID, fire=drain._default_fire) == 1
    failed = _stop(SID, True)["reason"]
    assert run_id in failed and "failed" in failed and not _stop(SID, True)
