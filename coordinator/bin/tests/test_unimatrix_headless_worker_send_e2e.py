"""A headless Codex worker with no live roster row sends through unimatrix-send and the real router; an unattributed send halts its row with the refusal text."""
import asyncio
import importlib.util
import os
import types
import uuid
from pathlib import Path

import pytest

from coordinator_core.codex_runner import sandbox_preflight, worker_attribution as wa
from coordinator_core.codex_runner import workflow as agents

BIN = Path(__file__).resolve().parents[1]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix_peer_router_e2e", "unimatrix-peer-router.py")
us = _load("unimatrix_send_e2e", "unimatrix-send.py")

RUN, ROW = "e2erun0123456789", "C4"
PARENT = "headless-parent-native"
PEER_THREAD = "01a1b6aa-0000-7000-8000-000000000001"
REFUSAL = "no unique live sender binding"
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}
NATIVE_IDENTITY_SLOTS = ("MUSE_SESSION_ID", "MUSE_THREAD_ID", "VIBE_SESSION_ID", "CODEX_THREAD_ID",
                         "ANTIGRAVITY_CONVERSATION_ID", "UNIMATRIX_GROK_SESSION_ID", "CLAUDE_SESSION_ID",
                         "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID")


ROOT_ROW = {"cwd": "/w", "source": "cli", "thread_source": "user", "agent_path": None}


class _AnyRoot(dict):
    """State-DB stand-in in which every thread id is an independently sendable CLI root."""

    def get(self, key, default=None):
        return ROOT_ROW

    def __contains__(self, key):
        return True

    def __getitem__(self, key):
        return ROOT_ROW


class _InProcessRouter:
    """Stands in for the router client module: every request goes through the real Router._dispatch."""
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, router) -> None:
        self.router = router

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req):
        return asyncio.run(self.router._dispatch(dict(req)))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    home.mkdir()
    for key, sub in (("COORDINATOR_SETTINGS_HOME", "settings"), ("CLAUDE_CONFIG_DIR", "claude"),
                     ("VIBE_HOME", "vibe"), ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / sub))
    for key in NATIVE_IDENTITY_SLOTS:
        monkeypatch.delenv(key, raising=False)
    for sub in ("sessions", "eps", "state"):
        (tmp_path / sub).mkdir()
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: _AnyRoot())
    monkeypatch.setattr(pr.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))
    seen = []

    async def codex(peer, text):
        seen.append((peer["name"], text))
        return f"codex saw: {text}"

    router = pr.Router([{"name": "codex-a", "vendor": "codex", "target": PEER_THREAD, "codexPid": os.getpid()}],
                       sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                       endpoint_dir=tmp_path / "eps", adapters={"codex": codex})
    monkeypatch.setattr(us, "_router", lambda: _InProcessRouter(router))
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    monkeypatch.setattr(us, "_grok_target", lambda: "")
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: "")
    monkeypatch.setattr(us, "_muse_ancestor_root", lambda *a, **k: "")
    return {"tmp": tmp_path, "seen": seen}


def _worker_env(monkeypatch) -> dict:
    """The env the runner gives a worker: a fresh native thread, the run/row keys, the headless parent's id."""
    thread = str(uuid.uuid4())
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", PARENT)
    monkeypatch.setenv(wa.RUN_ENV, RUN)
    monkeypatch.setenv(wa.ROW_ENV, ROW)
    return {wa.RUN_ENV: RUN, wa.ROW_ENV: ROW, "thread": thread}


def test_attributed_headless_worker_send_reaches_the_peer_stamped_with_the_worker_name(rig, monkeypatch, capsys):
    env = _worker_env(monkeypatch)
    proc = types.SimpleNamespace(pid=os.getpid())
    agents._record_worker_attribution(env, proc, PARENT, rig["tmp"], thread_id=env["thread"])
    rc = us.main(["--to", "codex-a", "ping-from-worker"])
    assert rc == 0, capsys.readouterr().err
    assert len(rig["seen"]) == 1
    peer, text = rig["seen"][0]
    assert peer == "codex-a" and "ping-from-worker" in text
    assert f"[worker-{RUN[:8]}-{ROW}]" in text
    assert wa.read_refusal(RUN, ROW) is None


def test_spawn_time_record_without_a_thread_id_still_binds_the_worker(rig, monkeypatch, capsys):
    env = _worker_env(monkeypatch)
    agents._record_worker_attribution(env, types.SimpleNamespace(pid=os.getpid()), PARENT, rig["tmp"])
    assert us.main(["--to", "codex-a", "ping-early"]) == 0, capsys.readouterr().err
    assert f"[worker-{RUN[:8]}-{ROW}]" in rig["seen"][0][1]


def test_record_for_another_thread_is_refused_and_recorded(rig, monkeypatch, capsys):
    env = _worker_env(monkeypatch)
    agents._record_worker_attribution(env, types.SimpleNamespace(pid=os.getpid()), PARENT, rig["tmp"],
                                      thread_id=str(uuid.uuid4()))
    assert us.main(["--to", "codex-a", "ping"]) == 1
    assert REFUSAL in capsys.readouterr().err and rig["seen"] == []
    assert REFUSAL in wa.read_refusal(RUN, ROW)


def test_unattributed_send_exits_1_and_the_row_halts_with_the_refusal_text(rig, monkeypatch, capsys):
    _worker_env(monkeypatch)
    assert us.main(["--to", "codex-a", "ping"]) == 1
    assert REFUSAL in capsys.readouterr().err
    assert rig["seen"] == []
    assert REFUSAL in wa.read_refusal(RUN, ROW)

    repo = rig["tmp"] / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: False)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: ["codex"])
    monkeypatch.setattr(agents, "shape_codex_child", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "_protected_observer_path", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "_run_admitted", lambda argv, prompt, *, env, **_kw: types.SimpleNamespace(pid=1, returncode=0))
    with pytest.raises(agents.AgentFailed) as caught:
        agents.run_agent("x", {"schema": SCHEMA}, repo_root=repo, artifact_dir=rig["tmp"] / "agent",
                         run_id=RUN, request_id=ROW)
    assert REFUSAL in str(caught.value) and "send refused" in str(caught.value)
