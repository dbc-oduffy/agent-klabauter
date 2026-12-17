"""A real unimatrix-agy-leg.py subprocess exits with its agy session: no parent pid, lock gone, pid dead."""
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

BIN = Path(__file__).resolve().parents[1]
CONV = "0cf351a3-6538-4a9b-814c-52b1b75a596c"
LEG = BIN / "unimatrix-agy-leg.py"
WIN = sys.platform == "win32"
EXIT_WITHIN = 20


def _transport():
    spec = importlib.util.spec_from_file_location("lifecycle_transport", BIN / "unimatrix-local-transport.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Leg:
    """One leg subprocess over an endpoint under tmp_path; brain and presence dirs live there too."""

    def __init__(self, tmp_path, grace, parent_pid=None, router_started=False):
        self.tmp = tmp_path
        self.presence = tmp_path / "presence"
        self.presence.mkdir()
        (tmp_path / "brain").mkdir()
        self.endpoint = rf"\\.\pipe\LOCAL\agy-leg-life-{uuid.uuid4().hex}" if WIN else "leg.sock"
        env = {k: v for k, v in os.environ.items()
               if k not in ("AGY_LEG_PARENT_PID", "AGY_LEG_OWNER_PID", "AGY_LEG_ROUTER_STARTED", "ANTIGRAVITY_CSRF_TOKEN",
                            "ANTIGRAVITY_LS_ADDRESS")}
        env.update({
            "ANTIGRAVITY_CONVERSATION_ID": CONV,
            "AGY_BRAIN_DIR": str(tmp_path / "brain"),
            "AGY_LEG_LOG": str(tmp_path / "leg.log"),
            "AGY_LEG_SPOOL": str(tmp_path / "q.jsonl"),
            "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"),
            "AGY_LEG_POLL_SECS": "0.1",
            "AGY_LEG_GRACE_SECS": str(grace),
        })
        if parent_pid is not None:
            env["AGY_LEG_PARENT_PID"] = str(parent_pid)
        if router_started:
            env["AGY_LEG_ROUTER_STARTED"] = "1"
        self.proc = subprocess.Popen(
            [sys.executable, str(LEG), self.endpoint], cwd=tmp_path, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    @property
    def log(self):
        path = self.tmp / "leg.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def wait_started(self):
        deadline = time.monotonic() + EXIT_WITHIN
        while "start" not in self.log and self.proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "start" in self.log

    def hold_presence(self):
        path = self.presence / f"{CONV}.lock"
        path.write_bytes(b"\0")
        held = open(path, "r+b")
        assert _transport().lock_file(held) is True
        return held

    def endpoint_gone(self):
        return WIN or not (self.tmp / self.endpoint).exists()

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)


@pytest.fixture
def make_leg(tmp_path):
    legs = []

    def make(grace, parent_pid=None, router_started=False):
        leg = Leg(tmp_path, grace, parent_pid, router_started)
        legs.append(leg)
        return leg

    yield make
    for leg in legs:
        leg.close()


def test_leg_with_no_parent_pid_exits_once_its_session_is_gone_and_unlinks_its_endpoint(make_leg):
    leg = make_leg(grace=0.5)
    assert leg.proc.wait(timeout=EXIT_WITHIN) == 0
    assert "agy session gone" in leg.log and "agy parent gone" not in leg.log
    assert leg.endpoint_gone()


def test_leg_stays_up_while_the_presence_lock_is_held_and_exits_once_released(make_leg):
    leg = make_leg(grace=0.5)
    held = leg.hold_presence()
    try:
        leg.wait_started()
        time.sleep(2.0)  # four grace periods
        assert leg.proc.poll() is None
        assert leg.endpoint_gone() is WIN
    finally:
        held.close()
    assert leg.proc.wait(timeout=EXIT_WITHIN) == 0
    assert leg.endpoint_gone()


def test_leg_exits_when_its_recorded_agy_pid_is_dead_even_inside_the_grace(make_leg):
    dead = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    dead.wait()
    leg = make_leg(grace=3600, parent_pid=dead.pid)
    assert leg.proc.wait(timeout=EXIT_WITHIN) == 0
    assert leg.endpoint_gone()


def test_leg_with_a_live_recorded_agy_pid_keeps_serving_past_the_grace(make_leg):
    leg = make_leg(grace=0.2, parent_pid=os.getpid())
    leg.wait_started()
    time.sleep(1.5)
    assert leg.proc.poll() is None


def _dead_pid():
    dead = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    dead.wait()
    return dead.pid


def test_leg_with_a_dead_parent_pid_stays_while_its_conversation_is_live(make_leg):
    leg = make_leg(grace=0.2, parent_pid=_dead_pid())
    held = leg.hold_presence()
    try:
        leg.wait_started()
        time.sleep(1.5)  # seven graces
        assert leg.proc.poll() is None
    finally:
        held.close()
    assert leg.proc.wait(timeout=EXIT_WITHIN) == 0  # conversation dead: now it exits
    assert "agy session gone" in leg.log


def test_router_started_leg_stays_while_its_conversation_is_live_then_exits_when_it_is_gone(make_leg):
    leg = make_leg(grace=0.2, router_started=True)
    held = leg.hold_presence()
    try:
        leg.wait_started()
        time.sleep(1.5)  # seven graces
        assert leg.proc.poll() is None
    finally:
        held.close()
    assert leg.proc.wait(timeout=EXIT_WITHIN) == 0
    assert "agy session gone" in leg.log
    assert leg.endpoint_gone()


def test_router_started_leg_has_no_presence_grace_exit_though_no_router_pid_is_held(make_leg):
    leg = make_leg(grace=0.2, router_started=True)
    leg.wait_started()
    time.sleep(1.5)  # seven graces with the presence lock never held
    assert leg.proc.poll() is None


def test_a_leg_that_exits_with_no_live_lock_and_a_dead_agy_pid_logs_that_cause(make_leg):
    leg = make_leg(grace=3600, parent_pid=_dead_pid())
    assert leg.proc.wait(timeout=EXIT_WITHIN) == 0
    assert "agy session gone" in leg.log and "'presence_held': False" in leg.log and "'agy_pid_alive': False" in leg.log


@pytest.fixture
def inproc_leg(monkeypatch):
    spec = importlib.util.spec_from_file_location("lifecycle_leg_gone", LEG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", CONV)
    monkeypatch.delenv("AGY_LEG_ROUTER_STARTED", raising=False)
    monkeypatch.delenv("AGY_LEG_PARENT_PID", raising=False)
    monkeypatch.setattr(mod, "_SEEN_HELD", False)
    monkeypatch.setattr(mod, "_STARTED", time.time())
    monkeypatch.setattr(mod, "_PID_STARTS", {})
    return mod


def test_a_recycled_parent_pid_reads_as_gone_but_the_same_process_reads_live(inproc_leg, monkeypatch):
    monkeypatch.setenv("AGY_LEG_PARENT_PID", str(os.getpid()))
    inproc_leg._stamp_pid_starts()
    assert inproc_leg._PID_STARTS["AGY_LEG_PARENT_PID"]
    assert inproc_leg.session_gone() is False
    inproc_leg._PID_STARTS["AGY_LEG_PARENT_PID"] = "not-this-process-start"
    assert inproc_leg.session_gone() is True


def test_an_owner_pid_env_is_never_read(inproc_leg, monkeypatch):
    monkeypatch.setenv("AGY_LEG_OWNER_PID", str(os.getpid()))
    monkeypatch.setattr(inproc_leg, "_STARTED", time.time() - 3600)
    inproc_leg._stamp_pid_starts()
    assert "AGY_LEG_OWNER_PID" not in inproc_leg._PID_STARTS
    assert inproc_leg.session_gone() is True  # a live pid in the old owner var holds nothing


def test_the_liveness_check_spawns_no_process(inproc_leg, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("session_gone spawned a process")

    monkeypatch.setenv("AGY_LEG_PARENT_PID", str(os.getpid()))
    inproc_leg._stamp_pid_starts()
    for name in ("Popen", "run", "call", "check_output", "check_call"):
        monkeypatch.setattr(subprocess, name, refuse)
    monkeypatch.setattr(os, "system", refuse)
    assert inproc_leg.session_gone() is False
    monkeypatch.setenv("AGY_LEG_ROUTER_STARTED", "1")
    assert inproc_leg.session_gone() is False


def test_a_router_started_leg_never_seeing_the_lock_held_exits_past_the_ceiling(inproc_leg, monkeypatch):
    monkeypatch.setenv("AGY_LEG_ROUTER_STARTED", "1")
    assert inproc_leg.session_gone() is False
    monkeypatch.setattr(inproc_leg, "_STARTED", time.time() - inproc_leg.ROUTER_UNHELD_MAX_SECS - 5)
    assert inproc_leg.session_gone() is True


def _hook_module():
    spec = importlib.util.spec_from_file_location("lifecycle_hook_pretool", BIN / "unimatrix-agy-hook-pretool.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_line_a_router_started_leg_spooled_is_claimed_after_its_record_is_gone(inproc_leg, monkeypatch, tmp_path):
    monkeypatch.setattr(inproc_leg, "LOG", str(tmp_path / "leg.log"))
    monkeypatch.setenv("AGY_LEG_SPOOL", str(tmp_path / f"{CONV}.queue.jsonl"))
    monkeypatch.setenv("AGY_LEG_ROUTER_STARTED", "1")
    monkeypatch.setattr(inproc_leg, "_PENDING", True)
    inproc_leg.enqueue("hello from the router leg")
    assert not (tmp_path / f"{CONV}.json").exists()
    steps = _hook_module().spool_steps(CONV, tmp_path)
    assert [s["systemMessage"]["systemMessage"] for s in steps] == ["hello from the router leg"]
    assert not (tmp_path / f"{CONV}.queue.wake").exists()


def test_spool_reply_hint_only_targets_people(monkeypatch, tmp_path):
    hook = _hook_module()
    spool = tmp_path / "claimed.jsonl"
    rows = [
        {"from": "workflow.fire", "text": "Workflow halted"},
        {"text": "[from workflow.fire on Mac] Workflow halted"},
        {"from": "bridge", "text": "[from workflow.fire (unknown) via bridge]\nWorkflow halted"},
        {"from": "peer-x", "text": "Hello"},
    ]
    spool.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    monkeypatch.setattr(hook, "claim_spool", lambda *args: [spool])
    messages = [step["systemMessage"]["systemMessage"] for step in hook.spool_steps(CONV, tmp_path)]
    assert messages[:3] == [row["text"] for row in rows[:3]]
    assert "Reply to peer-x" in messages[3]


def test_a_line_a_leg_not_router_started_spooled_leaves_no_wake_file(inproc_leg, monkeypatch, tmp_path):
    monkeypatch.setattr(inproc_leg, "LOG", str(tmp_path / "leg.log"))
    monkeypatch.setenv("AGY_LEG_SPOOL", str(tmp_path / f"{CONV}.queue.jsonl"))
    monkeypatch.setattr(inproc_leg, "_PENDING", True)
    inproc_leg.enqueue("hello")
    assert not (tmp_path / f"{CONV}.queue.wake").exists()
    assert _hook_module().spool_steps(CONV, tmp_path) == []
