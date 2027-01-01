import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import proc
from _unimatrix.adapters import agy


def load(script):
    spec = importlib.util.spec_from_file_location(script, BIN / f"{script}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    for key in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "COORDINATOR_PARENT_SESSION_ID",
                "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)
    store = tmp_path / "conversations"
    store.mkdir()
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
    for conv in ("first", "second"):  # enrollment needs a readable store with no parent mark
        con = sqlite3.connect(store / f"{conv}.db")
        con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"plain",))
        con.commit()
        con.close()
    return tmp_path / "unimatrix" / "agy-legs"


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.spawns_process
def test_pending_sessions_use_the_owner_generation_and_retire_on_exit(state, monkeypatch, crash):
    owner = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    sess = load("unimatrix-agy-hook-sessionstart")
    router = load("unimatrix-peer-router")
    hook = load("unimatrix-agy-hook-pretool")
    monkeypatch.setattr(sess, "_child_session", lambda payload, engine_root=None: False)
    monkeypatch.setattr(hook, "agy_ancestor_pid", lambda: owner.pid)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned a pending leg"))
    monkeypatch.setattr(agy, "to_leg", lambda *a: pytest.fail("connected to a processless leg"))
    try:
        for conv in ("first", "second"):
            assert sess.register({"conversationId": conv}, owner.pid)
        pending = {}
        assert router.load_leg_peers(state, pending_out=pending) == []
        assert {row["target"] for row in pending.values()} == {"first", "second"}
        row = next(row for row in pending.values() if row["target"] == "first")
        receipt = asyncio.run(agy.AgyAdapter().deliver(row, "owner message", from_="codex-root"))
        assert receipt["queued"] and receipt["msg_id"] and "reply" not in receipt
        data = json.loads((state / "first.json").read_text())
        assert "pid" not in data and "endpoint" not in data and data["agy_proc_start"] == proc.proc_start(owner.pid)
        steps = hook.pre_invocation_reply({"conversationId": "first"})["injectSteps"]
        assert len(steps) == 1 and "owner message" in steps[0]["systemMessage"]["systemMessage"]
        hook.release_claims()
        assert hook.pre_invocation_reply({"conversationId": "first"}) == {}
        assert router.sweep_dead_leg_records(state) == []
        if crash:
            owner.kill()
        owner.communicate(timeout=5)
        assert router.load_leg_peers(state, pending_out={}) == []
        assert not (state / "first.json").exists() and not (state / "second.json").exists()
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=5)


def test_unknown_or_reused_pending_owner_is_never_routed_or_upgraded(state, monkeypatch):
    launch = load("unimatrix-agy-hook-launch")
    roster = load("unimatrix-roster")
    router = load("unimatrix-peer-router")
    sidecar = load("unimatrix-agy-sidecar")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned for stale owner"))
    assert launch.start({"conversationId": "unknown"}, roster, state) == "unverified-owner"
    assert not (state / "unknown.json").exists()
    row = {"mode": "pending", "spooled": True, "conversation": "child",
           "agy_pid": os.getpid(), "agy_proc_start": "different-generation"}
    (state / "child.json").write_text(json.dumps(row))
    (state / "child.log").touch()
    hub = sidecar.Hub(launch, roster, os.getpid(), "nonce")
    hub.upgrade_pending()
    out = asyncio.run(agy.AgyAdapter().deliver({"target": "child"}, "must not reach recycled pid"))
    assert out == agy.NO_LEG and not (state / "child.queue.jsonl").exists()
    assert router.sweep_dead_leg_records(state) == ["child.json"]


def test_closing_one_conversation_in_a_live_gui_retires_only_its_pending_record(state, monkeypatch):
    from _unimatrix import transport
    launch = load("unimatrix-agy-hook-launch")
    router = load("unimatrix-peer-router")
    roster = load("unimatrix-roster")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned for pending conversation"))
    presence = proc.agy_presence_dir()
    presence.mkdir(parents=True)
    with (presence / "closing.lock").open("w+b") as held:
        assert transport.lock_file(held)
        for conv in ["closing"] + [f"open-{n}" for n in range(49)]:
            assert launch.start({"conversationId": conv, "agyPid": os.getpid()}, roster, state) is None
        assert json.loads((state / "closing.json").read_text())["presence_bound"]
        pending = {}
        router.load_leg_peers(state, pending_out=pending)
        assert len(pending) == 50
        transport.unlock_file(held)
    pending = {}
    router.load_leg_peers(state, pending_out=pending)
    assert len(pending) == 49 and not (state / "closing.json").exists()


def test_sidecar_upgrades_only_a_matching_pending_owner_generation(state, monkeypatch):
    from types import SimpleNamespace
    launch = load("unimatrix-agy-hook-launch")
    sidecar = load("unimatrix-agy-sidecar")
    router = load("unimatrix-peer-router")
    roster = load("unimatrix-roster")
    assert launch.start({"conversationId": "same", "agyPid": os.getpid()}, roster, state) is None
    pending = {}
    router.load_leg_peers(state, pending_out=pending)
    (name,) = pending
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "fixture")
    children = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: children.append(argv) or
                        SimpleNamespace(pid=os.getpid(), poll=lambda: None))
    sidecar.Hub(launch, roster, os.getpid(), "nonce").upgrade_pending()
    upgraded = json.loads((state / "same.json").read_text())
    assert len(children) == 1 and upgraded["mode"] == "live" and upgraded["name"] == name
    assert upgraded["agy_proc_start"] == proc.proc_start(os.getpid())
