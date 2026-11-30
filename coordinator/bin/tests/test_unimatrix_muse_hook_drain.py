"""Exact-root enrollment, queue custody and consumption through Muse's real hook contract."""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from _unimatrix.adapters import muse
    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    path = muse._native_record(sid)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                "process_generation_hint": f"pid={os.getpid()}"}))
    native = [{"sessionId": sid, "openedBy": "tui"}]
    calls = []
    def listing(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"sessions": native}))
    monkeypatch.setattr(muse.shutil, "which", lambda name: sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", listing)
    return muse, sid, path, native, calls


def hook(root, event, emit=None):
    muse, sid, *_ = root
    out = []
    muse.handle_hook({"hook_event_name": event, "session_id": sid}, emit or out.append)
    return out


def send(root, text="nonce"):
    muse, sid, *_ = root
    return asyncio.run(muse.deliver({"target": sid, "source_name": "codex.box"}, text))


def test_root_lease_routes_once_and_neighbors_remain_isolated(root, monkeypatch):
    muse, sid, path, native, calls = root
    assert "not enrolled" in send(root)
    assert not hook(root, "SessionStart")
    assert muse.discover_peers() == [{"name": "muse-" + sid, "vendor": "muse", "target": sid}]
    assert muse.live_sender() == sid
    first, second = send(root), send(root, "second")
    assert first["queued"] and second["queued"] and first["msg_id"] != second["msg_id"]
    monkeypatch.setenv("MUSE_THREAD_ID", str(uuid.uuid4()))
    assert muse.live_sender() is None and not hook(root, "UserPromptSubmit")
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    assert hook(root, "UserPromptSubmit") == [{"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": "[unimatrix from codex.box] nonce\n\n"
                                                                "[unimatrix from codex.box] second"}}]
    assert not hook(root, "UserPromptSubmit")
    assert not hook(root, "SessionEnd")
    assert not muse.discover_peers() and "not enrolled" in send(root)
    assert len(calls) == 1


@pytest.mark.parametrize("invalid", ["side", "exec", "duplicate", "excluded", "unrelated", "foreign_id"])
def test_side_roots_and_unverified_owners_never_enroll(root, invalid, monkeypatch):
    muse, sid, path, native, calls = root
    row = json.loads(path.read_text())
    if invalid == "side":
        native[0]["sideOf"] = str(uuid.uuid4())
    elif invalid == "exec":
        native[0]["openedBy"] = "exec"
    elif invalid == "duplicate":
        native.append(dict(native[0]))
    elif invalid == "excluded":
        row["target_eligibility"] = "launch_excluded"
    elif invalid == "unrelated":
        monkeypatch.setattr(muse, "_ancestor", lambda pid: False)
    else:
        row["session_id"] = str(uuid.uuid4())
    path.write_text(json.dumps(row))
    hook(root, "SessionStart")
    assert not muse.discover_peers() and not muse.live_sender() and "not enrolled" in send(root)


def test_dead_or_recycled_owner_refused_and_queue_not_inherited(root, monkeypatch):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    monkeypatch.setattr(muse.proc, "proc_start", lambda pid: "recycled")
    assert not muse.discover_peers() and "not enrolled" in send(root) and not muse.live_sender()
    assert not hook(root, "UserPromptSubmit")
    assert list(muse._legs().glob("custody/*.retired"))


def test_full_queue_preserves_earlier_custody_and_ambiguous_hook_output_is_not_replayed(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    monkeypatch.setattr(muse, "SPOOL_MAX_BYTES", 4)
    assert "full" in send(root, "later")
    def broken(output):
        assert output["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] nonce"
        raise BrokenPipeError()
    with pytest.raises(BrokenPipeError):
        hook(root, "UserPromptSubmit", broken)
    assert not hook(root, "UserPromptSubmit") and list(muse._legs().glob("custody/*.claimed"))


def test_session_end_preserves_pending_custody_and_releases_active_files(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    receipt = send(root)
    hook(root, "SessionEnd")
    directory = muse._legs()
    assert not (directory / f"{sid}.json").exists() and not (directory / f"{sid}.queue").exists()
    assert json.loads(next((directory / "custody").glob("*.retired")).read_text())["id"] == receipt["msg_id"]
    assert not list(directory.glob("*.queue.lock"))


def test_failed_queue_replacement_keeps_earlier_receipt(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root, "first")["queued"]

    def fail_replace(source, destination):
        raise OSError("write failure")

    with monkeypatch.context() as patch:
        patch.setattr(muse.os, "replace", fail_replace)
        assert "receipt unavailable" in send(root, "second")
    output = hook(root, "UserPromptSubmit")
    assert output[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] first"


REGISTERED = "repo-muse-um01-3"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A stamped engine whose external_registry registers into the settings home like the real one."""
    import types
    import coordinator_core.session as session_pkg
    base = tmp_path / "engine"
    (base / "coordinator_core").mkdir(parents=True)
    (base / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    calls = []
    fake = types.ModuleType("coordinator_core.session.external_registry")
    fake.outcome = {"address_version": 1, "name": REGISTERED}

    def register_current(payload):
        calls.append(payload)
        if isinstance(fake.outcome, Exception):
            raise fake.outcome
        return fake.outcome

    fake.register_current = register_current
    monkeypatch.setitem(sys.modules, "coordinator_core.session.external_registry", fake)
    monkeypatch.setattr(session_pkg, "external_registry", fake, raising=False)
    return base, fake, calls


def announce(root, engine, event, **extra):
    muse, sid, *_ = root
    base, *_ = engine
    out = []
    muse.handle_hook({"hook_event_name": event, "session_id": sid, "cwd": str(base), **extra}, out.append,
                     identity=lambda payload: muse.register_identity(payload, str(base)))
    return out


def test_session_start_registers_and_tells_the_session_its_address_and_send_command(root, engine):
    muse, sid, *_ = root
    (out,) = announce(root, engine, "SessionStart")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert f"Your Unimatrix session name is {REGISTERED}" in context
    assert "unimatrix-send.py" in context and "--to" in context
    call = engine[2][0]
    assert call["provider"] == "muse" and call["session_id"] == sid and call["hook_event_name"] == "SessionStart"
    assert announce(root, engine, "UserPromptSubmit") == [] and len(engine[2]) == 1


def test_the_first_prompt_announces_when_session_start_did_not_and_carries_queued_mail(root, engine):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    (out,) = announce(root, engine, "UserPromptSubmit")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.index("Your Unimatrix session name") < context.index("[unimatrix from codex.box] nonce")
    assert announce(root, engine, "UserPromptSubmit") == []


def test_a_failed_registration_still_names_the_raw_routable_address_and_the_cause(root, engine):
    muse, sid, *_ = root
    engine[1].outcome = ZeroDivisionError("boom")
    (out,) = announce(root, engine, "SessionStart")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert f"muse-{sid}" in context and "ZeroDivisionError" in context


def test_a_missing_or_unstamped_engine_is_named_never_silent(root, engine):
    muse, sid, *_ = root
    base = engine[0]
    (base / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
    (out,) = announce(root, engine, "SessionStart")
    assert "not a stamped engine checkout" in out["hookSpecificOutput"]["additionalContext"] and not engine[2]
    assert "HookRootsError" in muse.register_identity({"session_id": sid}, None, "HookRootsError: repos.agent_klabauter unset")


def test_a_worker_row_and_a_subagent_get_no_address(root, engine):
    muse, sid, *_ = root
    engine[1].outcome = {"name": "muse-repo-abcdef12"}
    assert announce(root, engine, "SessionStart") == []
    assert muse.register_identity({"session_id": sid, "agent_id": "child"}, str(engine[0])) is None


def test_session_end_and_an_unenrolled_root_register_nothing(root, engine, monkeypatch):
    announce(root, engine, "SessionEnd")
    assert not engine[2]
    monkeypatch.setenv("MUSE_THREAD_ID", str(uuid.uuid4()))
    assert announce(root, engine, "SessionStart") == [] and not engine[2]


def test_the_installed_script_resolves_the_engine_from_the_registry_with_the_settings_variable_unset(root, tmp_path, monkeypatch):
    import importlib.util
    bin_dir = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("muse_drain_script", bin_dir / "unimatrix-muse-hook-drain.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    home = tmp_path / "home" / ".agent-coordinator-settings"
    (home / "machine-local").mkdir(parents=True)
    engine_dir = tmp_path / "klabauter"
    engine_dir.mkdir()
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    found, error = script.resolve_roots(None, str(tmp_path / "moved-away"))
    assert found is None and "repos.agent_klabauter" in error and "HookRootsError" in error
    (home / "machine-local" / "registry.toml").write_text(
        f'[repos]\nagent_klabauter = "{engine_dir.as_posix()}"\n', encoding="utf-8")
    found, error = script.resolve_roots(None, str(tmp_path / "moved-away"))
    assert (found, error) == (str(engine_dir), None)
    assert os.environ["COORDINATOR_SETTINGS_HOME"] == str(home)


def test_roster_shows_the_registered_name_and_keeps_the_raw_address_as_a_send_alias(root, engine):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    assert muse.discover_peers() == [{"name": f"muse-{sid}", "vendor": "muse", "target": sid}]
    registry = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "host-sessions" / "muse"
    registry.mkdir(parents=True)
    (registry / f"{sid}.json").write_text(json.dumps({"provider": "muse", "session_id": sid, "name": REGISTERED}))
    assert muse.discover_peers() == [{"name": REGISTERED, "vendor": "muse", "target": sid, "aliases": [f"muse-{sid}"]}]
    (registry / f"{sid}.json").write_text(json.dumps({"provider": "muse", "session_id": sid, "name": REGISTERED,
                                                     "ended_at": 1}))
    assert muse.discover_peers()[0]["name"] == f"muse-{sid}"
