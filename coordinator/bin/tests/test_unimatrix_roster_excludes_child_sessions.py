"""A child Claude session is never listed, never mirrored out, and its pushed inbound mirror is dropped."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
REMOTE = "example-operator@machine-a"
CHILD_SID = "573f2f78-b2b8-4f96-84da-dee4cb0e6fcd"
TOP_SID = "7f441137-d197-47b2-9b8f-5740218c6b21"


@pytest.fixture
def near(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_roster_child", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sess = tmp_path / "sessions"
    sess.mkdir()
    monkeypatch.setattr(mod, "sessions_dir", lambda: str(sess))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mod._liveness(), "entry_live", lambda d: True)
    mod.sess = sess
    return mod


def pushed(near, name, sid, **extra):
    sock = f"pushed-{name}.sock"
    entry = {"pid": os.getpid(), "name": f"{name}.box", "unimatrixMirrorName": name, "unimatrixMirror": True,
             "messagingSocketPath": sock, "sessionId": sid, "kind": "interactive", "unimatrixBox": "box", **extra}
    path = near.sess / f"{name}.json"
    path.write_text(json.dumps(entry))
    key = near.sess / near.key_name(os.getpid(), sock)
    key.write_text(json.dumps({"peerToken": "a" * 32}))
    return path, key, entry


def test_sdk_child_pushed_mirror_is_dropped_and_top_level_kept(near):
    child, child_key, _ = pushed(near, "agent-klabauter-30", CHILD_SID, entrypoint="sdk-cli")
    top, top_key, _ = pushed(near, "agent-klabauter-7f", TOP_SID, entrypoint="cli")
    said = []
    near.prune_child_inbound_mirrors(said.append)
    assert not child.exists() and not child_key.exists()
    assert top.exists() and top_key.exists()
    assert len(said) == 1 and "agent-klabauter-30" in said[0]


@pytest.mark.parametrize("marker", [{"agentId": "a1"}, {"isSidechain": True}, {"role": "worker"}])
def test_other_child_proofs_are_dropped(near, marker):
    child, _, _ = pushed(near, "child", CHILD_SID, entrypoint="cli", **marker)
    near.prune_child_inbound_mirrors(lambda m: None)
    assert not child.exists()


def test_harness_file_and_reply_inbox_are_never_pruned(near):
    harness = near.sess / "31108.json"
    harness.write_text(json.dumps({"pid": 31108, "sessionId": CHILD_SID, "entrypoint": "sdk-cli",
                                   "name": "agent-klabauter-30"}))
    inbox, _, _ = pushed(near, "inbox", CHILD_SID, entrypoint="sdk-cli", unimatrixReplyInbox=True)
    near.prune_child_inbound_mirrors(lambda m: None)
    assert harness.exists() and inbox.exists()


def test_far_rows_prunes_child_mirror_on_the_production_path(near):
    child, _, _ = pushed(near, "agent-klabauter-30", CHILD_SID, entrypoint="sdk-cli")
    near.far_rows([], REMOTE, set(), lambda m: None)
    assert not child.exists()


def test_child_far_row_is_not_mirrored_out_nor_listed(near):
    far = {"entry": {"pid": 9, "name": "agent-klabauter-30", "sessionId": CHILD_SID, "vendor": "claude",
                     "kind": "interactive", "entrypoint": "sdk-cli", "messagingSocketPath": "far.sock"},
           "key_name": "9.key", "key": ""}
    assert near.far_rows([far], REMOTE, set(), lambda m: None) == {}
    assert not near.entry_listed({**far["entry"], "pid": os.getpid()})
    cfg = SimpleNamespace(remote=REMOTE, key="k", tunnel_remote=None)
    assert near.mirror_request({"far.sock": far}, cfg, {}, [])["routes"] == []


def _registered_role(tmp_path, monkeypatch, entrypoint):
    from coordinator_core.session import external_registry as registry
    monkeypatch.setattr(registry, "_claude_host", lambda: SimpleNamespace(pid=os.getpid(), create_time=lambda: 1.0))
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_JOB_MODE", raising=False)
    if entrypoint is None:
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    payload = {"session_id": CHILD_SID, "cwd": str(tmp_path), "source": "startup", "hook_event_name": "SessionStart"}
    return registry.register_claude_current(payload, tmp_path / "hs")["role"]


def test_sdk_headless_claude_launch_records_a_worker_role(tmp_path, monkeypatch):
    assert _registered_role(tmp_path, monkeypatch, "sdk-cli") == "worker"


@pytest.mark.parametrize("entrypoint", ["cli", None])
def test_interactive_claude_launch_still_records_em(tmp_path, monkeypatch, entrypoint):
    assert _registered_role(tmp_path, monkeypatch, entrypoint) == "em"


def test_holder_scan_skips_a_non_em_row_without_a_face_spawn_or_holder_gone(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_router_holder_scan_em", BIN / "unimatrix-peer-router.py")
    pr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pr)
    rows = [{"name": "em-face", "vendor": "codex", "target": "t1", "role": "em"}]
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda *_: {"t1": {"source": "cli", "thread_source": "user"}})
    hub = pr.Router(rows, sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state")
    hub.peers["sub-face"] = {"name": "sub-face", "vendor": "codex", "target": "t2", "role": "agent"}
    surveyed, logged, spawned = [], [], []
    monkeypatch.setattr(pr._liveness(), "codex_holders_live",
                        lambda peers: surveyed.append(set(peers)) or {n: False for n in peers})
    monkeypatch.setattr(hub, "log", lambda *a: logged.append(a))
    monkeypatch.setattr(hub, "_spawn_face", lambda name: spawned.append(name))
    asyncio.run(hub._drop_dead_holders())
    assert surveyed == [{"em-face"}]
    assert hub.dead_holders == {"em-face"}
    assert ("holder-gone", "em-face") in logged and ("holder-gone", "sub-face") not in logged
    assert spawned == []
