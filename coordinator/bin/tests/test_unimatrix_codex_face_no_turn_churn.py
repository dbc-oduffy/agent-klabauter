"""A Codex face is registered only for an EM, and a per-turn stdio child never writes a peers row or holder."""
import asyncio
import importlib.util
import json
import os
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_codex_no_churn", BIN / "unimatrix-peer-codex.py")
pcx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pcx)

pytestmark = [pytest.mark.complete]

THREAD = "0d6c7a52-2f0e-4c53-9f8d-3a1b5e7c9d10"
WORKER_ENV = ("COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER")


@pytest.fixture(autouse=True)
def _clean_worker_env(monkeypatch):
    for var in WORKER_ENV:
        monkeypatch.delenv(var, raising=False)


def _bind(registry, **extra):
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{THREAD}.json").write_text(json.dumps({
        "schema_version": 1, "provider": "codex", "session_id": THREAD, "address_version": 1,
        "name": "machine-a-codex-face-1", "box": pcx.socket.gethostname(), **extra}), encoding="utf-8")


def _em_row(peers, holder_pid):
    peers.write_text(json.dumps([{
        "name": "machine-a-codex-face-1", "vendor": "codex", "target": THREAD, "role": "em",
        "codexPid": holder_pid, "codexProcStart": "t0"}]), encoding="utf-8")


class _Child:
    """A stdio app-server child: answers every call, replies to the turn, and records that it spawned."""
    spawned = 0

    def __init__(self):
        self.proc = types.SimpleNamespace(pid=4242)
        self.pending = []

    @classmethod
    async def spawn(cls, cwd=None):
        cls.spawned += 1
        return cls()

    async def call(self, method, params, timeout=None):
        if method == "turn/start":
            self.pending = [
                json.dumps({"method": "item/completed", "params": {
                    "threadId": params["threadId"], "turnId": "t1",
                    "item": {"id": "a", "type": "agentMessage", "text": "reply"}}}),
                json.dumps({"method": "turn/completed", "params": {
                    "threadId": params["threadId"], "turn": {"id": "t1", "status": "completed"}}})]
            return {"turn": {"id": "t1"}}
        return {"thread": {"id": THREAD}} if method == "thread/start" else {}

    async def send(self, text):
        pass

    async def recv(self):
        return self.pending.pop(0)

    async def close(self):
        pass


def _forbid_register(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("stdio_turn must not register a face")
    monkeypatch.setattr(pcx, "register_face", boom)


@pytest.mark.parametrize("has_row", [True, False], ids=["em-row-with-live-holder", "worker-thread"])
def test_stdio_turn_leaves_peers_json_byte_identical(tmp_path, monkeypatch, has_row):
    peers = tmp_path / "peers.json"
    if has_row:
        _em_row(peers, os.getpid())
    before = peers.read_bytes() if peers.exists() else None
    monkeypatch.setattr(pcx, "StdioClient", _Child)
    monkeypatch.setattr(pcx, "rollout_path", lambda tid: None)
    _forbid_register(monkeypatch)
    assert asyncio.run(pcx.stdio_turn(THREAD, "hi")) == "reply"
    assert (peers.read_bytes() if peers.exists() else None) == before


def test_register_face_writes_nothing_for_a_retained_worker_even_when_launched(tmp_path):
    registry, peers = tmp_path / "reg", tmp_path / "peers.json"
    _bind(registry, role="worker", agent_id="agent-1")
    assert pcx.register_face(THREAD, os.getpid(), peers_file=peers, registry_dir=registry, launched=True) == "not-em"
    assert not peers.exists()


@pytest.mark.parametrize("var,value", [("COORDINATOR_PARENT_SESSION_ID", "parent-1"),
                                        ("COORDINATOR_AGENT_ROLE", "worker"),
                                        ("COORDINATOR_AGENT_WORKER", "1")])
def test_register_face_writes_nothing_under_worker_env(tmp_path, monkeypatch, var, value):
    registry, peers = tmp_path / "reg", tmp_path / "peers.json"
    _bind(registry)
    monkeypatch.setenv(var, value)
    assert pcx.register_face(THREAD, os.getpid(), peers_file=peers, registry_dir=registry, launched=True) == "not-em"
    assert not peers.exists()


def test_register_face_without_launch_or_em_row_writes_nothing(tmp_path):
    registry, peers = tmp_path / "reg", tmp_path / "peers.json"
    _bind(registry)
    assert pcx.register_face(THREAD, os.getpid(), peers_file=peers, registry_dir=registry) == "not-em"
    assert not peers.exists()


def test_register_face_for_a_thread_with_an_em_row_rebinds_without_launch(tmp_path):
    registry, peers = tmp_path / "reg", tmp_path / "peers.json"
    _bind(registry)
    _em_row(peers, 1)
    assert pcx.register_face(THREAD, os.getpid(), peers_file=peers, registry_dir=registry) == "rebound"
    assert json.loads(peers.read_text(encoding="utf-8"))[0]["codexPid"] == os.getpid()


def test_register_face_for_a_launched_thread_adds_an_em_row(tmp_path):
    registry, peers = tmp_path / "reg", tmp_path / "peers.json"
    _bind(registry)
    assert pcx.register_face(THREAD, os.getpid(), peers_file=peers, registry_dir=registry, launched=True) == "added"
    assert json.loads(peers.read_text(encoding="utf-8"))[0]["role"] == "em"
