"""An unchanged delivered bridge notice stays silent on repeat reads, ticks and reconnects; a changed outcome is sent.

Drives workflow.fire_status, completion.on_idle_tick and session_ceremonies.retry_pending_notifications
against a real fake Codex proxy process that loses the reply to its first thread/queue/add.
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

import pytest

from coordinator_core import session_ceremonies
from coordinator_core.agent_pipe import bridge, roster
from coordinator_core.ops.workflow_fire import completion, fire, headless, op

pytestmark = pytest.mark.spawns_process

FAKE = Path(__file__).parent / "fixtures" / "fake_app_server.py"
PEER = "codex-peer"
THREAD = "thread-1"
FID = "f-pm"
TRIES = 25


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.registry = tmp_path / "fires"
        self.registry.mkdir(parents=True)
        self.wire = tmp_path / "codex-queue-wire.jsonl"
        self.repo = tmp_path / "repo"
        self.repo.mkdir()

    def bind(self, scenario: str = "queue_ack_lost") -> None:
        roster.bind(PEER, "codex", THREAD, argv=[sys.executable, str(FAKE), scenario])

    def unbind(self) -> None:
        data = roster._load()
        data.pop(PEER, None)
        roster._store(data)

    def adds(self) -> list[dict]:
        if not self.wire.exists():
            return []
        rows = [json.loads(line) for line in self.wire.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row["params"] for row in rows if row.get("method") == "thread/queue/add"]

    def ids(self) -> list[str]:
        return [a["clientUserMessageId"] for a in self.adds()]

    def mark(self, kind: str, client_id: str) -> None:
        with open(f"{self.wire}.{kind}", "a", encoding="utf-8") as handle:
            handle.write(client_id + "\n")

    def path(self, fid: str = FID) -> Path:
        return self.registry / f"{fid}.json"

    def write_fire(self, fid: str = FID, **fields) -> None:
        record = {
            "fire_id": fid, "executor": "headless", "state": "exited", "exit_code": None,
            "outcome": "unknown", "landing": None, "journal_path": "journal.jsonl",
            "notify_to": PEER, "repo_root": str(self.repo), "ended_at": time.time(),
        }
        record.update(fields)
        fire._write_record(self.path(fid), record)

    def rewrite_without_notice(self, fid: str = FID, **fields) -> None:
        """What a late headless writer persists: its in-memory record, without the notice fields."""
        record = fire._read_record(self.path(fid))
        for key in ("notified_at", "notify_status", "notify_error"):
            record.pop(key, None)
        record.update(fields)
        headless._save(self.path(fid), record)

    def record(self, fid: str = FID) -> dict:
        return fire._read_record(self.path(fid))

    def status(self, fid: str = FID) -> dict:
        return op._workflow_fire_status({"fire_id": fid}, self.repo)

    def tick(self) -> bool:
        completion._next_tick = 0.0
        return completion.on_idle_tick([self.repo])

    def ceremony_tick(self) -> None:
        session_ceremonies.retry_pending_notifications()


def until(step, done, tries: int = TRIES, pause: float = 0.05) -> bool:
    """Run step until done() holds; the wire or record state ends the loop, never a patched timeout."""
    for _ in range(tries):
        if done():
            return True
        step()
        time.sleep(pause)
    return done()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    from coordinator_core.ops.workflow_fire import authority

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    e = Env(tmp_path / "work")
    monkeypatch.setenv("FAKE_CODEX_QUEUE_LOG", str(e.wire))
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: e.registry)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("verified-test-em", "em", {}))
    monkeypatch.setattr(fire, "fire_workflow", lambda *a, **kw: pytest.fail("workflow.fire must never refire a run"))
    completion._active.clear()
    completion._scans.clear()
    completion._scan_stamps.clear()
    session_ceremonies._pending_scan = None
    session_ceremonies._pending_active.clear()
    e.bind()
    return e


def make_ceremony(env: Env) -> Path:
    from coordinator_core.ops.session_ceremonies import _runs

    run_dir = _runs() / uuid.uuid4().hex
    run_dir.mkdir(parents=True)
    (run_dir / "request.json").write_text(json.dumps({"notify_to": PEER}), encoding="utf-8")
    (run_dir / "result.json").write_text(json.dumps(
        {"state": "phase-done", "exit_code": 0, "ceremony_completed": False}), encoding="utf-8")
    pending = run_dir.parent / "pending-notifications"
    pending.mkdir(exist_ok=True)
    (pending / (run_dir.name + ".json")).write_text(json.dumps({"run_dir": str(run_dir), "target": PEER}), encoding="utf-8")
    return run_dir


def first_notice_lost(env: Env) -> str:
    """Send the first notice through the lost-reply proxy; return the client id that reached the wire."""
    assert until(env.status, lambda: len(env.adds()) >= 1), "no thread/queue/add reached the wire"
    return env.ids()[0]


def test_fire_lost_reply_is_not_resent_by_reads_or_ticks(env: Env) -> None:
    env.write_fire()
    first_notice_lost(env)
    for _ in range(3):
        env.status()
    for _ in range(3):
        env.tick()
    assert len(env.adds()) == 1
    assert until(env.status, lambda: env.record().get("notified_at")), env.record()
    assert len(env.adds()) == 1


def test_fire_after_the_queued_add_is_consumed_stays_silent(env: Env) -> None:
    env.write_fire()
    cid = first_notice_lost(env)
    env.mark("consumed", cid)
    for _ in range(3):
        env.status()
    for _ in range(3):
        env.tick()
    assert len(env.adds()) == 1
    assert until(env.status, lambda: env.record().get("notified_at")), env.record()
    assert len(env.adds()) == 1


def test_ceremony_lost_reply_is_not_resent_by_retry_ticks(env: Env) -> None:
    make_ceremony(env)
    assert until(env.ceremony_tick, lambda: len(env.adds()) >= 1)
    for _ in range(4):
        env.ceremony_tick()
    assert len(env.adds()) == 1


def test_ceremony_result_write_failing_after_acceptance_is_not_resent(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.bind("queue")
    make_ceremony(env)
    real =session_ceremonies._write_json
    failures = []

    def fail_once(path, value):
        if not failures:
            failures.append(path)
            raise OSError("disk full")
        real(path, value)

    monkeypatch.setattr(session_ceremonies, "_write_json", fail_once)
    assert until(env.ceremony_tick, lambda: len(env.adds()) >= 1)
    assert failures
    for _ in range(4):
        env.ceremony_tick()
    assert len(env.adds()) == 1


def test_late_headless_writer_and_a_changed_outcome(env: Env) -> None:
    env.bind("queue")
    env.write_fire()
    assert until(env.status, lambda: env.record().get("notified_at"))
    assert len(env.adds()) == 1
    env.rewrite_without_notice()
    for _ in range(3):
        env.status()
    env.tick()
    assert len(env.adds()) == 1

    env.rewrite_without_notice(exit_code=0, outcome="clean", landing={"landed": True, "commit": "abc123"})
    assert until(env.status, lambda: len(env.adds()) >= 2)
    for _ in range(3):
        env.status()
    assert len(env.adds()) == 2
    first, second = env.ids()
    assert first != second


def test_changed_outcome_while_paused_is_held_then_sent_by_a_tick_alone(env: Env) -> None:
    env.bind("queue")
    env.write_fire()
    assert until(env.status, lambda: env.record().get("notified_at"))
    env.rewrite_without_notice(exit_code=0, outcome="clean", landing={"landed": True, "commit": "abc123"})
    assert until(env.status, lambda: len(env.adds()) >= 2)
    assert until(env.status, lambda: env.record().get("notified_at"))

    bridge.set_pause("workflow.fire", PEER)
    env.rewrite_without_notice(exit_code=1, outcome="failed", landing={"landed": False})
    for _ in range(3):
        env.tick()
        env.status()
    assert len(env.adds()) == 2
    assert env.record()["state"] == "exited" and not env.record().get("notified_at")
    assert env.tick() is True

    bridge.set_pause("workflow.fire", PEER, False)
    assert until(env.tick, lambda: len(env.adds()) >= 3)
    for _ in range(2):
        env.tick()
    assert len(env.adds()) == 3
    assert len(set(env.ids())) == 3


@pytest.mark.parametrize("control", ["pause", "mute"])
def test_paused_or_muted_route_sends_nothing_and_stays_pending(env: Env, control: str) -> None:
    env.bind("queue")
    env.write_fire(state="exited")
    on, off = ((lambda: bridge.set_pause("workflow.fire", PEER)), (lambda: bridge.set_pause("workflow.fire", PEER, False))) \
        if control == "pause" else ((lambda: bridge.set_mute(PEER)), (lambda: bridge.set_mute(PEER, False)))
    on()
    for _ in range(3):
        env.status()
        env.tick()
    assert env.adds() == []
    record = env.record()
    assert record["state"] == "exited" and not record.get("notified_at")
    off()
    assert until(env.status, lambda: len(env.adds()) >= 1)
    for _ in range(2):
        env.status()
    assert len(env.adds()) == 1


def test_unreachable_queue_list_after_a_lost_reply_sends_nothing(env: Env) -> None:
    env.write_fire()
    first_notice_lost(env)
    Path(f"{env.wire}.listdown").write_text("1", encoding="utf-8")
    for _ in range(3):
        env.status()
        env.tick()
    assert len(env.adds()) == 1
    assert not env.record().get("notified_at")
    Path(f"{env.wire}.listdown").unlink()
    assert until(env.status, lambda: env.record().get("notified_at"))
    assert len(env.adds()) == 1


def test_add_absent_from_both_reads_is_sent_again_with_the_same_id(env: Env) -> None:
    env.write_fire()
    cid = first_notice_lost(env)
    env.mark("dropped", cid)
    assert until(env.status, lambda: env.record().get("notified_at")), env.record()
    assert env.ids() == [cid, cid]
    for _ in range(2):
        env.status()
    assert len(env.adds()) == 2


def test_target_unbound_for_one_tick_then_rebound_is_not_resent(env: Env) -> None:
    env.write_fire()
    first_notice_lost(env)
    env.unbind()
    env.tick()
    assert len(env.adds()) == 1
    env.bind()
    assert until(env.tick, lambda: env.record().get("notified_at") or len(env.adds()) > 1)
    for _ in range(2):
        env.tick()
    assert len(env.adds()) == 1
