"""joint_land_receipt: the receipt, its exclusive start claim, liveness by recorded pid, and the refused-key rule."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import joint_land_receipt as jlr

A = "ask-20261121T100000-aaaaaa"
B = "ask-20261121T101000-bbbbbb"
C = "ask-20261121T102000-cccccc"


class Spawns:
    def __init__(self, ok: bool = True) -> None:
        self.calls: list = []
        self.ok = ok

    def __call__(self, root: Path, ids: list) -> bool:
        self.calls.append((root, list(ids)))
        return self.ok


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def test_start_claims_writes_started_and_spawns_once(tmp_path):
    spawn = Spawns()
    reply = jlr.start(tmp_path, [B, A], leg_key="k1", spawn=spawn)
    assert reply["status"] == jlr.STARTED and reply["leg_key"] == "k1" and reply["ids"] == [A, B]
    assert Path(reply["receipt"]) == jlr.receipt_path(tmp_path, [A, B])
    assert Path(reply["receipt"]).parent.name == A
    assert len(spawn.calls) == 1 and spawn.calls[0][1] == [A, B]
    assert jlr.read(tmp_path, [B, A])["status"] == jlr.STARTED


def test_second_start_while_the_first_worker_has_no_pid_yet_spawns_nothing(tmp_path):
    spawn = Spawns()
    jlr.start(tmp_path, [A, B], spawn=spawn)
    again = jlr.start(tmp_path, [B, A], spawn=spawn)
    assert again["status"] == jlr.STARTED and len(spawn.calls) == 1


def test_a_running_worker_with_a_live_pid_is_not_restarted(tmp_path):
    spawn = Spawns()
    jlr.start(tmp_path, [A, B], spawn=spawn)
    reply = jlr.record_worker_pid(tmp_path, [A, B])
    assert reply["status"] == jlr.RUNNING and reply["pid"] == os.getpid()
    marker = jlr._marker_path(tmp_path, [A, B])
    os.utime(marker, (0, 0))
    again = jlr.start(tmp_path, [A, B], spawn=spawn)
    assert again["status"] == jlr.RUNNING and len(spawn.calls) == 1


def test_a_recorded_pid_that_is_gone_is_a_death_verdict_and_the_landing_restarts(tmp_path):
    spawn = Spawns()
    jlr.start(tmp_path, [A, B], leg_key="k", spawn=spawn)
    jlr.update(tmp_path, [A, B], status=jlr.RUNNING, pid=_dead_pid())
    jlr._marker_path(tmp_path, [A, B]).write_text(str(_dead_pid()), encoding="ascii")
    reply = jlr.start(tmp_path, [A, B], leg_key="k", spawn=spawn)
    assert reply["status"] == jlr.STARTED and len(spawn.calls) == 2


def test_a_pidless_marker_past_the_start_grace_is_reclaimed(tmp_path):
    spawn = Spawns()
    jlr.start(tmp_path, [A, B], spawn=spawn)
    os.utime(jlr._marker_path(tmp_path, [A, B]), (0, 0))
    jlr.start(tmp_path, [A, B], spawn=spawn)
    assert len(spawn.calls) == 2


def test_landed_receipt_is_returned_and_never_respawned(tmp_path):
    spawn = Spawns()
    jlr.write(tmp_path, [A, B], {"status": jlr.LANDED, "sha": "f" * 40})
    for key in (None, "other"):
        reply = jlr.start(tmp_path, [A, B], leg_key=key, spawn=spawn)
        assert reply["status"] == jlr.LANDED and reply["sha"] == "f" * 40
    assert spawn.calls == []


def test_refused_receipt_stays_until_the_leg_key_changes(tmp_path):
    spawn = Spawns()
    jlr.write(tmp_path, [A, B], {"status": jlr.REFUSED, "reason": "joint-red", "leg_key": "k1"})
    for key in (None, "k1"):
        reply = jlr.start(tmp_path, [A, B], leg_key=key, spawn=spawn)
        assert reply["status"] == jlr.REFUSED and reply["reason"] == "joint-red"
    assert spawn.calls == []
    fresh = jlr.start(tmp_path, [A, B], leg_key="k2", spawn=spawn)
    assert fresh["status"] == jlr.STARTED and fresh["leg_key"] == "k2" and len(spawn.calls) == 1


def test_failed_spawn_leaves_no_receipt_no_marker_and_a_retry_spawns(tmp_path):
    bad = Spawns(ok=False)
    reply = jlr.start(tmp_path, [A, B], spawn=bad)
    assert reply["status"] == jlr.REFUSED and "did not start" in reply["reason"]
    assert jlr.read(tmp_path, [A, B]) is None and not jlr._marker_path(tmp_path, [A, B]).exists()
    good = Spawns()
    assert jlr.start(tmp_path, [A, B], spawn=good)["status"] == jlr.STARTED and len(good.calls) == 1


def test_concurrent_starts_spawn_one_worker(tmp_path):
    spawn = Spawns()
    gate = threading.Barrier(8)
    replies: list = []

    def go() -> None:
        gate.wait()
        replies.append(jlr.start(tmp_path, [A, B], spawn=spawn))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(spawn.calls) == 1 and len(replies) == 8
    assert {r["status"] for r in replies} == {jlr.STARTED}


def test_id_sets_sharing_a_first_id_keep_separate_receipts(tmp_path):
    spawn = Spawns()
    jlr.start(tmp_path, [A, B], spawn=spawn)
    jlr.start(tmp_path, [A, C], spawn=spawn)
    assert len(spawn.calls) == 2
    assert jlr.receipt_path(tmp_path, [A, B]) != jlr.receipt_path(tmp_path, [A, C])
    assert jlr.read(tmp_path, [A, C])["ids"] == [A, C]


def test_unsafe_id_replies_refused_without_a_spawn(tmp_path):
    spawn = Spawns()
    reply = jlr.start(tmp_path, ["../x", A], spawn=spawn)
    assert reply["status"] == jlr.REFUSED and spawn.calls == []


def test_write_is_atomic_and_leaves_no_temp_file(tmp_path):
    jlr.write(tmp_path, [A, B], {"status": jlr.LANDED, "sha": "a" * 40})
    jlr.update(tmp_path, [A, B], note="x")
    names = sorted(p.name for p in jlr.receipt_path(tmp_path, [A, B]).parent.iterdir())
    assert names == [jlr.receipt_path(tmp_path, [A, B]).name]
    assert jlr.read(tmp_path, [A, B])["sha"] == "a" * 40


def test_read_rejects_a_receipt_of_other_ids_or_a_bad_status(tmp_path):
    path = jlr.receipt_path(tmp_path, [A, B])
    path.parent.mkdir(parents=True)
    path.write_text('{"status": "landed", "ids": ["x", "y"]}', encoding="utf-8")
    assert jlr.read(tmp_path, [A, B]) is None
    path.write_text('{"status": "weird", "ids": ["%s", "%s"]}' % (A, B), encoding="utf-8")
    assert jlr.read(tmp_path, [A, B]) is None
    path.write_text("not json", encoding="utf-8")
    assert jlr.read(tmp_path, [A, B]) is None


def test_default_spawn_runs_the_worker_script_through_spawn_detached(tmp_path, monkeypatch):
    seen: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: seen.append((a, k)) or True)
    reply = jlr.start(tmp_path, [B, A])
    assert reply["status"] == jlr.STARTED
    (repo_root, script, args), kwargs = seen[0]
    assert script.endswith("joint_land_background.py") and kwargs == {"site_free": True}
    assert args == ["--repo-root", str(tmp_path), "--joint", A, B]
    assert Path(repo_root, "coordinator_core").is_dir()


@pytest.mark.parametrize("status", [jlr.STARTED, jlr.RUNNING])
def test_a_started_or_running_receipt_with_no_marker_is_reclaimed(tmp_path, status):
    spawn = Spawns()
    jlr.write(tmp_path, [A, B], {"status": status, "pid": _dead_pid()})
    assert jlr.start(tmp_path, [A, B], spawn=spawn)["status"] == jlr.STARTED
    assert len(spawn.calls) == 1
