"""PreInvocation enrolls a top-level agy conversation that SessionStart could not yet prove; children and cwd-less payloads never enroll."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))

CONV = "82e935ab-2417-4d91-af72-45c276295639"
TOP = b"\x0a\x03model"
CHILD = b"\x0a\x10parent_cascade_id\x12\x04abcd"


def load(script):
    spec = importlib.util.spec_from_file_location(script, BIN / f"{script}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _store(root, conv, data):
    con = sqlite3.connect(root / f"{conv}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    if data is not None:
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (data,))
    con.commit()
    con.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    convs = tmp_path / "convs"
    convs.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(convs))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    for key in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "COORDINATOR_PARENT_SESSION_ID",
                "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)
    owner_pid = os.getpid()
    hook = load("unimatrix-agy-hook-pretool")
    monkeypatch.setattr(hook, "agy_ancestor_pid", lambda: owner_pid)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned"))
    return {"hook": hook, "convs": convs, "cwd": str(cwd), "state": home / "unimatrix" / "agy-legs", "pid": owner_pid}


def _payload(env, **extra):
    return {"conversationId": CONV, "cwd": env["cwd"], **extra}


def test_zero_row_store_does_not_enroll_at_sessionstart(env):
    _store(env["convs"], CONV, None)
    sess = env["hook"].load_sibling("unimatrix-agy-hook-sessionstart")
    assert sess.register(_payload(env), env["pid"]) is False
    assert not (env["state"] / f"{CONV}.json").exists()


def test_first_preinvocation_after_top_level_row_enrolls_with_pid_and_cwd(env):
    _store(env["convs"], CONV, TOP)
    env["hook"].pre_invocation_reply(_payload(env))
    record = json.loads((env["state"] / f"{CONV}.json").read_text())
    assert record["agy_pid"] == env["pid"] and isinstance(record["agy_pid"], int)
    assert os.path.normcase(record["cwd"]) == os.path.normcase(env["cwd"])


def test_preinvocation_with_zero_rows_writes_no_leg_and_next_one_enrolls(env, monkeypatch):
    _store(env["convs"], CONV, None)
    find_pid = env["hook"].agy_ancestor_pid
    monkeypatch.setattr(env["hook"], "agy_ancestor_pid", lambda: pytest.fail("looked up PID before role proof"))
    env["hook"].pre_invocation_reply(_payload(env))
    assert not (env["state"] / f"{CONV}.json").exists()
    monkeypatch.setattr(env["hook"], "agy_ancestor_pid", find_pid)
    con = sqlite3.connect(env["convs"] / f"{CONV}.db")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (TOP,))
    con.commit()
    con.close()
    env["hook"].pre_invocation_reply(_payload(env))
    assert (env["state"] / f"{CONV}.json").is_file()


@pytest.mark.parametrize("pid", [None, True, 0])
def test_deferred_enrollment_requires_owner_pid_before_register(env, monkeypatch, pid):
    _store(env["convs"], CONV, TOP)
    sess = env["hook"].load_sibling("unimatrix-agy-hook-sessionstart")
    monkeypatch.setattr(sess, "register", lambda *args: pytest.fail("registered without a valid PID"))
    monkeypatch.setattr(env["hook"], "agy_ancestor_pid", lambda: pid)
    env["hook"].pre_invocation_reply(_payload(env))
    assert not (env["state"] / f"{CONV}.json").exists()


def test_preinvocation_fills_owner_and_cwd_in_router_pending_record(env):
    _store(env["convs"], CONV, TOP)
    env["state"].mkdir(parents=True)
    path = env["state"] / f"{CONV}.json"
    path.write_text(json.dumps({"mode": "pending", "conversation": CONV, "agy_pid": None, "cwd": None}))
    env["hook"].pre_invocation_reply(_payload(env))
    record = json.loads(path.read_text())
    assert record["agy_pid"] == env["pid"]
    assert os.path.normcase(record["cwd"]) == os.path.normcase(env["cwd"])


def test_payload_without_launch_dir_writes_no_leg(env):
    _store(env["convs"], CONV, TOP)
    env["hook"].pre_invocation_reply({"conversationId": CONV})
    assert not (env["state"] / f"{CONV}.json").exists()


def test_second_preinvocation_does_not_re_enroll(env):
    _store(env["convs"], CONV, TOP)
    env["hook"].pre_invocation_reply(_payload(env))
    assert (env["state"] / f"{CONV}.json").is_file()
    sess = env["hook"].load_sibling("unimatrix-agy-hook-sessionstart")
    calls = []
    sess.register = lambda *a, **kw: calls.append(a) or True
    env["hook"].pre_invocation_reply(_payload(env))
    assert calls == []


def test_child_conversation_gets_no_leg_record_from_either_hook(env):
    _store(env["convs"], CONV, CHILD)
    sess = env["hook"].load_sibling("unimatrix-agy-hook-sessionstart")
    assert sess.register(_payload(env), env["pid"]) is False
    assert env["hook"].pre_invocation_reply(_payload(env)) == {}
    assert not (env["state"] / f"{CONV}.json").exists()


def test_enroll_failure_never_raises(env):
    _store(env["convs"], CONV, TOP)
    sess = env["hook"].load_sibling("unimatrix-agy-hook-sessionstart")

    def boom(*a, **kw):
        raise RuntimeError("boom")

    sess.register = boom
    assert env["hook"].pre_invocation_reply(_payload(env)) == {}
