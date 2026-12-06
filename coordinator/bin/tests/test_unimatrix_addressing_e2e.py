"""unimatrix-send.py against a real unimatrix-peer-router.py process: a cased name delivers, a miss names the live sessions sharing its stem, --gem names the holder.

Both scripts run as subprocesses, isolated by environment only (test home, sessions dir, a short private
UNIMATRIX_LOOPBACK_SOCKS dir); the CLI is given only --to/text or --gem. The receiver is a private server
registered as a session in that sessions dir.
"""
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.complete, pytest.mark.skipif(os.name == "nt", reason="unix sockets"),
              pytest.mark.spawns_process, pytest.mark.cadence]

BIN = Path(__file__).resolve().parents[1]
ROUTER, SEND, ROSTER = BIN / "unimatrix-peer-router.py", BIN / "unimatrix-send.py", BIN / "unimatrix-roster.py"
RECEIVER = "Worker-Alpha"
GEM = "group-em-9d"
TEXT = "case folded hello"
TIMEOUT = 30


def _load(path, tag):
    spec = importlib.util.spec_from_file_location(tag, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Receiver:
    """A unix socket that records each connection's lines (auth, then frame) until EOF."""

    def __init__(self, path):
        self.got = []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(path)
        self.server.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as fh:
                self.got.append([json.loads(line) for line in fh if line.strip()])

    def close(self):
        self.server.close()


class World:
    def __init__(self, tmp_path, socks):
        self.socks = Path(socks)
        self.home = tmp_path / "home"
        self.config = self.home / "claude"
        self.sessions = self.config / "sessions"
        self.state = tmp_path / "router-state"
        for path in (self.sessions, self.state):
            path.mkdir(parents=True)
        self.env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
                    "COORDINATOR_SETTINGS_HOME": str(self.home / "settings"), "CLAUDE_CONFIG_DIR": str(self.config),
                    "CODEX_HOME": str(self.home / "codex"), "GROK_HOME": str(self.home / "grok"),
                    "AGY_BRAIN_DIR": str(self.home / "agy"), "UNIMATRIX_LOOPBACK_SOCKS": str(socks),
                    "UNIMATRIX_TEST_HOME": "1"}
        for key in ("SSH_CONNECTION", "SSH_CLIENT", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            self.env.pop(key, None)
        (self.home / "settings").mkdir()
        self.roster = _load(ROSTER, "e2e_roster")
        self.router_mod = _load(ROUTER, "e2e_router")
        self.router = None
        self.receiver = None
        self.holders = []
        self.log = tmp_path / "router.log"

    def holder_process(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.holders.append(proc)
        return proc.pid

    def register(self, name, pid, endpoint, session_id):
        roster = self.roster
        token = "".join(f"{b:02x}" for b in hashlib.sha256(name.encode()).digest()[:16])
        proc_start = roster.proc_start(pid)
        roster.write_peer_key(os.path.join(self.sessions, roster.key_name(pid, endpoint)),
                              {"peerToken": token, "procStart": proc_start, "pidDomain": roster.pid_domain()})
        now = int(time.time() * 1000)
        roster.write_json_atomic(os.path.join(self.sessions, f"{pid}.json"), {
            "pid": pid, "sessionId": session_id, "cwd": str(self.home), "startedAt": now, "procStart": proc_start,
            "peerProtocol": 1, "peerFeatures": [], "kind": "interactive", "entrypoint": "cli",
            "pidDomain": roster.pid_domain(), "messagingSocketPath": endpoint, "name": name, "nameSource": "derived",
            "nameSince": now, "status": "idle", "updatedAt": now, "statusUpdatedAt": now, "vendor": "claude",
            "box": self.router_mod._contract().local_box()})

    def start_receiver(self):
        endpoint = str(self.socks / "cc-msg-recv.sock")
        self.receiver = Receiver(endpoint)
        self.register(RECEIVER, self.holder_process(), endpoint, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

    def start_router(self):
        with open(self.log, "wb") as log:
            self.router = subprocess.Popen(
                [sys.executable, str(ROUTER), "--sessions-dir", str(self.sessions), "--state-dir", str(self.state)],
                env=self.env, stdout=log, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            assert self.router.poll() is None, "router exited: " + self.log.read_text(errors="replace")
            for sock in self.socks.glob("*.sock"):
                if sock.name == "cc-msg-recv.sock":
                    continue
                probe = socket.socket(socket.AF_UNIX)
                try:
                    probe.connect(str(sock))
                    return
                except OSError:
                    pass
                finally:
                    probe.close()
            time.sleep(0.1)
        raise AssertionError("router never listened: " + self.log.read_text(errors="replace"))

    def send(self, *argv):
        return subprocess.run([sys.executable, str(SEND), *argv], env=self.env, capture_output=True, text=True,
                              timeout=TIMEOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def close(self):
        if self.router and self.router.poll() is None:
            self.router.terminate()
            try:
                self.router.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.router.kill()
        for proc in self.holders:
            proc.kill()
            proc.wait()
        if self.receiver:
            self.receiver.close()


@pytest.fixture
def world(tmp_path):
    # trap: AF_UNIX paths cap near 104 bytes on macOS; tmp_path overruns it.
    socks = tempfile.mkdtemp(prefix="am", dir=None if os.name == "nt" else "/tmp")
    w = World(tmp_path, socks)
    try:
        yield w
    finally:
        w.close()
        shutil.rmtree(socks, ignore_errors=True)


@pytest.fixture
def live(world):
    world.start_receiver()
    world.register(GEM, world.holder_process(), str(world.socks / "cc-msg-gem.sock"), "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    world.start_router()
    return world


def _frames(world, count):
    deadline = time.monotonic() + 5
    while len(world.receiver.got) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return world.receiver.got


def test_a_differently_cased_name_of_a_unique_live_session_delivers_once(live):
    result = live.send("--to", RECEIVER.lower(), TEXT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"sent to {RECEIVER}" in result.stdout
    frames = _frames(live, 1)
    assert len(frames) == 1
    auth, frame = frames[0]
    assert auth["type"] == "auth"
    assert TEXT in frame["message"]["content"]


def test_an_exact_name_still_delivers_once(live):
    result = live.send("--to", RECEIVER, TEXT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_frames(live, 1)) == 1


def test_a_miss_names_the_stem_sharing_live_sessions_and_delivers_nothing(live):
    result = live.send("--to", "worker-alpa", TEXT)
    assert result.returncode == 1
    assert "no unique" not in result.stderr
    assert RECEIVER in result.stderr.partition("sharing its stem")[2]
    time.sleep(0.5)
    assert live.receiver.got == []


def test_gem_names_the_live_holder_and_how_to_reach_it_without_a_router(world):
    world.register(GEM, world.holder_process(), str(world.socks / "cc-msg-gem.sock"), "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    result = world.send("--gem")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith(f"G-EM: {GEM} (")
    assert f"reach: unimatrix-send.py --to {GEM} '<message>'" in result.stdout


def test_gem_with_no_holder_exits_one_and_says_vacant(world):
    world.start_receiver()
    result = world.send("--gem")
    assert result.returncode == 1
    assert "G-EM" in result.stderr and GEM not in result.stdout
