"""End-to-end replay: unimatrix-send.py (default arguments) to an agy face with no leg, then the PreInvocation hook, the roster listing and the router rescan."""
import asyncio
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
CONV = "5ec501ad-60aa-4bbb-9ccc-0123456789ab"
DEAD_PID = 2 ** 22 + 12345


def load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = load("unimatrix-peer-router.py", "unimatrix_peer_router_e2e")
us = load("unimatrix-send.py", "unimatrix_send_e2e")
pre = load("unimatrix-agy-hook-pretool.py", "unimatrix_agy_hook_pretool_e2e")
launch = load("unimatrix-agy-hook-launch.py", "unimatrix_agy_hook_launch_e2e")
roster = load("unimatrix-roster.py", "unimatrix_roster_e2e")


class _Pid:
    """The child a stubbed spawn returns."""

    pid = 31337

    def wait(self):
        return 0

    def poll(self):
        return None


class _SubprocessWith:
    """The `subprocess` module with `Popen` replaced for one importer only, so the shared module's `run` stays real."""

    def __init__(self, **overrides):
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return getattr(subprocess, name)


class _RouterShim:
    """The router module with its endpoint pinned to the test router: `unimatrix-send.py` still runs with no `--endpoint-dir`, and never touches the box's own router."""

    def __init__(self, real, ctl):
        self._real, self._ctl = real, ctl
        self.ROUTER_ENDPOINT_SEED = real.ROUTER_ENDPOINT_SEED

    def endpoint_path(self, seed, endpoint_dir=None):
        return self._ctl

    def request_line(self, ctl, req, *a, **kw):
        return self._real.request_line(ctl, req, *a, **kw)


@pytest.fixture
def settings(monkeypatch):
    """A fixture settings home, brain dir and presence dir; the conversation has a transcript and no leg record."""
    root = Path(tempfile.mkdtemp(prefix="e2e-s-", dir="/tmp" if os.name != "nt" else None)).resolve()  # external-constraint: AF_UNIX path limit
    home = root / "settings"
    (home / "unimatrix").mkdir(parents=True)
    (root / "socks").mkdir()
    monkeypatch.setenv("UNIMATRIX_LOOPBACK_SOCKS", str(root / "socks"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(root / "brain"))
    for var in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CONVERSATION_ID"):
        monkeypatch.delenv(var, raising=False)
    transcript = root / "brain" / CONV / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"source": "USER", "type": "USER_INPUT", "content": "hi"}) + "\n")
    yield home
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def box():
    d = Path(tempfile.mkdtemp(prefix="e2e-", dir="/tmp" if os.name != "nt" else None))  # AF_UNIX path limit
    for sub in ("sessions", "eps", "state"):
        (d / sub).mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated_router_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home: {})
    monkeypatch.setattr(pr.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))


@pytest.mark.skipif(os.name == "nt", reason="the router control endpoint is a unix socket in this suite")
def test_send_to_a_leg_less_agy_face_spools_drains_unlists_and_starts_one_named_leg(settings, box, monkeypatch, capsys):
    name = pr.readable_peer_name("agy", CONV)
    assert name.startswith("agy-session-") and hashlib.sha256(CONV.encode()).hexdigest()[:10] in name
    face = {"name": name, "vendor": "agy", "target": CONV}
    (settings / "unimatrix" / "peers.json").write_text(json.dumps([face]))
    legs = pr.default_legs_dir()
    assert legs == settings / "unimatrix" / "agy-legs" and not (legs / f"{CONV}.json").exists()

    spawned = []
    monkeypatch.setattr(pr._roster(), "spawn", lambda argv, **kw: spawned.append(argv) or _Pid())
    monkeypatch.setattr(us, "own_target", lambda *a, **k: None)
    monkeypatch.setattr(us, "own_session_name", lambda *a, **k: None)

    async def replay():
        r = pr.Router([face], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                      adapters=pr.default_adapters(), legs_dir=legs)
        await r.start()
        try:
            monkeypatch.setattr(us, "_router", lambda: _RouterShim(pr, r.ctl))
            assert name in r.dead_holders and len(spawned) == 1  # leg-gone at start: one pending-leg start
            rc = await asyncio.to_thread(us.main, ["--to", name, "ping from the e2e replay"])
            sent = capsys.readouterr()
            assert rc == 0, sent.err
            await r.refresh_discovered()
            await r.refresh_discovered()
            return sent.out, set(r.dead_holders)
        finally:
            await r.stop()

    out, dead = asyncio.run(replay())

    # 1. send at default arguments spools (never "no leg endpoint") and leaves a pending record.
    assert out.startswith(f"queued for {name}: ") and "no leg endpoint" not in out
    msg_id = out.split(f"queued for {name}: ", 1)[1].strip()
    rec = json.loads((legs / f"{CONV}.json").read_text())
    assert rec["mode"] == "pending" and rec["conversation"] == CONV and "pid" not in rec
    assert [json.loads(x)["id"] for x in (legs / f"{CONV}.queue.jsonl").read_text().splitlines()] == [msg_id]

    # 2. the PreInvocation hook main on that conversation injects the spooled line.
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV})))
    assert pre.main(["--event", "PreInvocation"]) == 0
    steps = json.loads(capsys.readouterr().out)["injectSteps"]
    assert any("ping from the e2e replay" in s["systemMessage"]["systemMessage"] for s in steps)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV})))
    assert pre.main(["--event", "PreInvocation"]) == 0
    assert json.loads(capsys.readouterr().out) == {}  # drained once

    # 3. the roster lists no leg-less agy session as reachable.
    me = os.getpid()
    row = {"name": name, "vendor": "agy", "pid": me, "procStart": roster.proc_start(me), "unimatrixRouterPid": me,
           "messagingSocketPath": "/tmp/cc-socks/agy.sock", "startedAt": int(time.time() * 1000)}
    assert not roster.entry_listed(row)
    assert not roster.entry_listed(dict(row, leg_mode="pending"))

    # 4. the router started exactly one pending leg, once across the rescans, and the launch keeps the face name.
    assert len(spawned) == 1 and name in dead
    req = json.loads(spawned[0][spawned[0].index("--request") + 1])
    assert req["conversationId"] == CONV and req["name"] == name and "ownerPid" not in req
    assert req["cwd"] is None and req["pending"] is True
    started = []
    live_child = type("_LiveChild", (_Pid,), {"pid": os.getpid()})()  # trap: launch stamps procStart from this pid; a nonexistent pid raises CalledProcessError on POSIX
    monkeypatch.setattr(launch, "subprocess", _SubprocessWith(Popen=lambda cmd, **kw: started.append(kw) or live_child))
    assert launch.main(["--request", json.dumps(req)]) == 0
    leg = json.loads((legs / f"{CONV}.json").read_text())
    assert leg["name"] == name and leg["mode"] == "pending" and leg["cwd"] is None and "owner_pid" not in leg
    assert "AGY_LEG_OWNER_PID" not in started[0]["env"]  # the leg is never tied to the router's pid


def test_leg_follows_its_conversation_never_its_spawning_parent(monkeypatch, tmp_path):
    leg = load("unimatrix-agy-leg.py", "unimatrix_agy_leg_e2e")
    (tmp_path / "brain").mkdir()
    (tmp_path / "presence").mkdir()
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", CONV)
    monkeypatch.delenv("AGY_LEG_OWNER_PID", raising=False)
    monkeypatch.delenv("AGY_LEG_ROUTER_STARTED", raising=False)
    monkeypatch.setenv("AGY_LEG_PARENT_PID", str(DEAD_PID))
    monkeypatch.setattr(leg, "_PID_STARTS", {})
    monkeypatch.setattr(leg, "_STARTED", time.time() - 3600)

    def no_spawn(*a, **kw):
        raise AssertionError("the liveness check spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setattr(subprocess, "run", no_spawn)
    assert leg.session_gone() is True  # dead parent, dead conversation: the leg exits
    lock = tmp_path / "presence" / f"{CONV}.lock"
    lock.write_bytes(b"\0")
    with open(lock, "r+b") as held:
        assert leg._liveness()._transport_mod.lock_file(held) is True
        for _ in range(3):
            assert leg.session_gone() is False  # dead parent, live conversation: the leg stays across polls
