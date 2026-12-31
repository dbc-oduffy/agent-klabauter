import subprocess
import os
import uuid

import psutil
import pytest

from coordinator_core.ops.workflow_fire import headless_em_grant as grant
from coordinator_core.ops.workflow_fire import host_submit
from coordinator_core.session import host_session_registry


@pytest.fixture
def allocation(tmp_path, monkeypatch):
    settings = tmp_path / "host"
    settings.mkdir(mode=0o700)
    monkeypatch.setenv(grant.SETTINGS_HOME_KEY, str(settings))
    sid = str(uuid.uuid4())
    env = {"COORDINATOR_SESSION_ID": sid, "CODEX_THREAD_ID": str(uuid.uuid4()),
           grant.HEADLESS_EM_TOKEN_ENV: grant.write_headless_em_grant(sid, "codex")}
    work = tmp_path / "workspace"
    work.mkdir()
    pid = os.getpid()
    birth = int(psutil.Process(pid).create_time())
    assert grant.observe_codex_registration(env, env["CODEX_THREAD_ID"], pid, str(work))
    row = dict(session_id=env["CODEX_THREAD_ID"], provider="codex", role="em", pid=pid,
               start_epoch=birth, cwd=str(work))
    monkeypatch.setattr(host_session_registry, "lookup", lambda native_id: row)
    params = dict(ask="Aggregate duplicate Elm values", ask_source="relayed", caller="codex-em")
    def receiver():
        return host_submit.HostSubmit(authorized_params=params, workspace=work,
                                      receipt_directory=settings, launcher_session_id=sid)
    return receiver, params, dict(caller_env=env, native_pid=pid, native_birth=birth)


def test_replay_and_refusals(allocation, monkeypatch):
    receiver, params, caller = allocation
    calls = []
    result = {"run_id": "r1", "fire": {"fire_id": "f1"}}
    monkeypatch.setattr(host_submit, "_engine_ask_submit", lambda p, w: calls.append(p) or result)
    for change in (dict(ask="different"), dict(ask_source="pm"), dict(backend="claude"), dict(cwd="/")):
        assert receiver().receive({**params, **change}, **caller)["refused"] == "issued-request-mismatch"
    for change in (dict(native_pid=0), dict(native_birth=0), dict(caller_env={})):
        assert receiver().receive(params, **{**caller, **change})["refused"] == "launch-identity-mismatch"
    assert not calls
    assert receiver().receive(params, **caller) == result
    assert receiver().receive(params, **caller) == result
    assert len(calls) == 1
    assert "session_id" not in calls[0]


def test_uncertain_receiver_outcome_is_not_reissued(allocation, monkeypatch):
    receiver, params, caller = allocation
    def interrupted(*args):
        raise RuntimeError("lost reply after dispatch")
    monkeypatch.setattr(host_submit, "_engine_ask_submit", interrupted)
    with pytest.raises(RuntimeError, match="lost reply"):
        receiver().receive(params, **caller)
    assert receiver().receive(params, **caller) == {"refused": "reconcile-existing-submit"}


def test_ordinary_receiver_supplies_launcher_identity_and_codex_route(allocation, monkeypatch):
    from coordinator_core.hooks import _engine_ask_gates
    from coordinator_core.ops.workflow_fire import op

    receiver, params, caller = allocation
    minted = []
    fired = []
    def mint(**kwargs):
        from coordinator_core.ops.workflow_fire.authority import require_submission_em
        assert require_submission_em(kwargs["session_id"], kwargs["cwd"]) is None
        minted.append(kwargs)
        return {"run_id": "issued", "script_path": "script", "sha256": "fixture"}
    def fire(kwargs, workspace):
        fired.append(kwargs)
        return {"refused": "fixture-fire-refusal", "reason": "fixture"}
    monkeypatch.setattr(_engine_ask_gates, "submit_ask", mint)
    monkeypatch.setattr(op, "_workflow_fire", fire)
    result = receiver().receive(params, **caller)
    assert minted[0]["session_id"] == caller["caller_env"]["COORDINATOR_SESSION_ID"]
    assert fired[0]["caller_session_id"] == minted[0]["session_id"]
    assert (fired[0]["backend"], fired[0]["executor"]) == ("codex", "headless")
    assert result["launch_observation"]["native_session_id"] == caller["caller_env"]["CODEX_THREAD_ID"]
    assert result["fire_error"] == "fixture-fire-refusal: fixture"
    assert receiver().receive(params, **caller) == result
    assert len(minted) == len(fired) == 1


def test_pending_claim_is_complete_when_first_visible(allocation, monkeypatch):
    import json
    import subprocess
    import sys

    receiver, params, caller = allocation
    primary = receiver()
    snapshots = []
    submits = []
    original_dump = json.dump
    original_link = os.link

    def observe():
        return subprocess.check_output(
            [sys.executable, "-c",
             "from pathlib import Path; import sys; p=Path(sys.argv[1]); "
             "sys.stdout.buffer.write(p.read_bytes() if p.exists() else b'absent')",
             str(primary.receipt)],
            timeout=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def after_claim():
        snapshots.append(observe())
        assert receiver().receive(params, **caller) == {"refused": "reconcile-existing-submit"}

    def pause_before_write(*args, **kwargs):
        after_claim()
        return original_dump(*args, **kwargs)

    def observe_link(source, target, *args, **kwargs):
        if target != primary.receipt:
            return original_link(source, target, *args, **kwargs)
        snapshots.append(observe())
        original_link(source, target, *args, **kwargs)
        after_claim()

    monkeypatch.setattr(host_submit.json, "dump", pause_before_write)
    monkeypatch.setattr(host_submit.os, "link", observe_link)
    result = {"run_id": "fixture"}
    monkeypatch.setattr(host_submit, "_engine_ask_submit", lambda p, w: submits.append(p) or result)
    assert primary.receive(params, **caller) == result
    assert receiver().receive(params, **caller) == result
    assert len(submits) == 1
    assert snapshots[0] == b"absent"
    assert json.loads(snapshots[1])["binding"]


def test_directory_sync_failure_does_not_dispatch_or_redrive(allocation, monkeypatch):
    import stat

    receiver, params, caller = allocation
    original_fsync = os.fsync
    submits = []

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        return original_fsync(fd)

    monkeypatch.setattr(host_submit.os, "fsync", fail_directory)
    monkeypatch.setattr(host_submit, "_engine_ask_submit", lambda p, w: submits.append(p))
    with pytest.raises(OSError, match="directory sync failed"):
        receiver().receive(params, **caller)
    assert receiver().receive(params, **caller) == {"refused": "reconcile-existing-submit"}
    assert not submits


@pytest.mark.parametrize("case", ["fresh", "replay", "claim", "forged"])
def test_bounded_receiver_at_expiry(allocation, monkeypatch, case):
    from coordinator_core.ops.workflow_fire import issued_deadline as contract

    receiver, params, caller = allocation
    primary = receiver()
    # The real clock is read on macOS only; every reading below is the stub's.
    boot, now = str(uuid.uuid4()), 1
    expires = now + 1
    current = now
    approval = contract.IssuedDeadline("fixture", contract.request_digest(params), boot, expires)
    original_publish = host_submit.HostSubmit._publish_pending
    result = {"run_id": "fixture"}
    dispatched = []
    monkeypatch.setattr(contract, "boot_clock", lambda: (boot, current))
    monkeypatch.setattr(host_submit, "_engine_ask_submit", lambda *args: dispatched.append(args) or result)

    def publish(self, binding):
        nonlocal current
        original_publish(self, binding)
        current = expires

    import inspect
    if "issued_deadline" in inspect.signature(host_submit.HostSubmit).parameters:
        primary = host_submit.HostSubmit(authorized_params=params, workspace=primary.workspace,
                                         receipt_directory=primary.receipt.parent,
                                         launcher_session_id=primary.launcher_session_id,
                                         issued_deadline=approval)
    if case in ("replay", "forged"):
        assert primary.receive(params, **caller) == result
    if case == "claim":
        monkeypatch.setattr(host_submit.HostSubmit, "_publish_pending", publish)
    else:
        current = expires
    if case == "forged":
        assert primary.receive(params, **{**caller, "native_birth": 0}) == {"refused": "launch-identity-mismatch"}
        assert dispatched and len(dispatched) == 1
    elif case == "replay":
        assert primary.receive(params, **caller) == result
        assert len(dispatched) == 1
    else:
        assert primary.receive(params, **caller) == {"refused": "issued-deadline-expired"}
        assert not dispatched
        if case == "fresh":
            assert not primary.receipt.exists()
        else:
            assert primary.receive(params, **caller) == {"refused": "issued-deadline-expired"}
