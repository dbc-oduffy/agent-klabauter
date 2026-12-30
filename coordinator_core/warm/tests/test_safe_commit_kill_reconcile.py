"""A REAL subprocess worker running `ceremony.commit_v2` under a dispatch key is killed at chosen
points; the reconcile poll (`server._store_poll`, the body of `warm.request_status`) answers from the
durable `safe_commit` land record and git alone: committed (+sha), not_committed (+exact retry
command) or inconclusive (no retry, `settles_on` named). Retry eligibility fails closed.

The worker is this module run with `-m`; its repo, key, kill point and params reach it through one
environment variable. Kill order mirrors `_terminate_overdue_worker`: the writers probe is
snapshotted by `stamp_killing`, then the worker dies.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import psutil
import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_intent
from coordinator_core.warm import dispatch_ack, dispatch_fence, server
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_CFG_ENV = "SAFE_COMMIT_KILL_CFG"
_WAIT = 120.0
_SID = "11111111-2222-4333-8444-555555555555"
_METHOD = "ceremony.commit_v2"
_ATTEMPT = "feedface"
_ENGINE_ROOT = Path(__file__).resolve().parents[3]

_REACHED = "reached"
_CHILD_PID = "child.pid"
_CHILD_RELEASE = "child.release"


# --- the worker (runs in the subprocess) ---


def _mark_reached(gate: Path) -> None:
    (gate / _REACHED).write_text("1", encoding="ascii")


def _hang() -> None:
    time.sleep(600)


def _worker_main() -> None:
    cfg = json.loads(os.environ[_CFG_ENV])
    gate = Path(cfg["gate"])
    case = cfg["case"]
    dispatch_fence.hold(cfg["claim_dir"], cfg["key"])
    real_paths = commit_v2.commit_paths

    if case == "before-commit":
        def _stuck(*args, **kwargs):
            _mark_reached(gate)
            _hang()

        commit_v2.commit_paths = _stuck
    elif case == "second-landing":
        calls = []

        def _first_then_stuck(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                return real_paths(*args, **kwargs)
            _mark_reached(gate)
            _hang()

        commit_v2.commit_paths = _first_then_stuck
    elif case == "lost-committed-mark":
        real_mark = land_intent.mark

        def _drop_committed(phase, sha=None, **fields):
            if phase == land_intent.PHASE_COMMITTED:
                return
            real_mark(phase, sha, **fields)

        land_intent.mark = _drop_committed

    commit_v2._handler(cfg["params"], repo_root=Path(cfg["repo"]) / ".git")

    if case == "after-commit-surviving-child":
        child = subprocess.Popen(
            [
                sys.executable, "-c",
                "import os, sys, time\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.05)",
                str(gate / _CHILD_RELEASE),
            ],
            **no_console_creationflags(),
        )
        (gate / _CHILD_PID).write_text(str(child.pid), encoding="ascii")
    _mark_reached(gate)
    _hang()


# --- the test side ---


def _git(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "state").mkdir()
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "state" / "n.txt").write_text("n\n", encoding="utf-8")
    _git(root, "add", "--", "a.txt", "state/n.txt")
    _git(root, "commit", "-q", "-m", "seed")
    (root / "a.txt").write_text("a2\n", encoding="utf-8")
    return root


@pytest.fixture
def ctx(tmp_path, repo, monkeypatch):
    """`(store, key, journal, claim_dir, gate, spawn)`: the accept-process store (journal beside the
    claims) installed as `server._ack_store`, and a spawner for the real worker."""
    claim_dir = tmp_path / "svc" / "dispatch-claims"
    claim_dir.mkdir(parents=True)
    gate = tmp_path / "gate"
    gate.mkdir()
    journal = dispatch_ack.journal_dir_beside(claim_dir)
    store = dispatch_ack.AckStore(boot_ns=0, journal_dir=journal)
    store.set_land_resolver(server._resolve_land_record)
    monkeypatch.setattr(server, "_ack_store", store)
    key = dispatch_ack.mint_key()
    assert store.admit(key, _METHOD)
    procs = []

    def spawn(case: str, params: dict) -> subprocess.Popen:
        cfg = {
            "case": case, "repo": str(repo), "claim_dir": str(claim_dir), "key": key,
            "gate": str(gate), "params": params,
        }
        env = {**os.environ, _CFG_ENV: json.dumps(cfg), "PYTHONPATH": str(_ENGINE_ROOT)}
        env.pop("COORDINATOR_WARM", None)
        err = open(gate / "worker.err", "wb")
        proc = subprocess.Popen(
            [sys.executable, "-m", "coordinator_core.warm.tests.test_safe_commit_kill_reconcile"],
            cwd=str(_ENGINE_ROOT), env=env, stdout=err, stderr=err, **no_console_creationflags(),
        )
        procs.append(proc)
        return proc

    yield store, key, journal, claim_dir, gate, spawn
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
    (gate / _CHILD_RELEASE).write_text("1", encoding="ascii")


def _params(**extra) -> dict:
    return {"paths": ["a.txt"], "message": f"change a\n\nAttempt-Id: {_ATTEMPT}", "session_id": _SID, **extra}


def _wait_reached(gate: Path, proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + _WAIT
    while time.monotonic() < deadline:
        if (gate / _REACHED).exists():
            return
        if proc.poll() is not None:
            raise AssertionError(f"worker exited early ({proc.returncode}): {(gate / 'worker.err').read_text()}")
        time.sleep(0.05)
    raise AssertionError("worker never reached its kill point")


def _kill(store, key, proc: subprocess.Popen) -> None:
    """The accept process's order: fence, `stamp_killing` with the writers probe, then the kill."""
    pid = proc.pid
    store.stamp_killing(
        key, pid, lambda: proc.poll() is None, writers_ended=server._writers_ended_probe(pid)
    )
    proc.kill()
    proc.wait(timeout=30)


def _poll(key: str) -> dict:
    out = server._store_poll({"key": key})
    assert out is not None
    return out


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _record(journal, key) -> dict:
    rec = dispatch_ack.read_land_intent(journal, key)
    assert rec is not None and rec["kind"] == land_intent.KIND_SAFE_COMMIT
    return rec


def test_killed_after_the_commit_polls_committed_with_the_sha(repo, ctx):
    store, key, journal, _claims, gate, spawn = ctx
    proc = spawn("after-commit", _params())
    _wait_reached(gate, proc)
    _kill(store, key, proc)

    poll = _poll(key)

    sha = _head(repo)
    assert poll["state"] == dispatch_ack.STATE_FINISHED
    assert poll["land_record"]["verdict"] == "committed" and poll["land_record"]["sha"] == sha
    assert poll["land_record"]["retry"] == {"eligible": False, "reason": "already committed"}
    assert _record(journal, key)["phase"] == "committed"


def test_a_lost_committed_mark_is_attributed_by_the_attempt_id_trailer(repo, ctx):
    store, key, journal, _claims, gate, spawn = ctx
    proc = spawn("lost-committed-mark", _params())
    _wait_reached(gate, proc)
    _kill(store, key, proc)
    rec = _record(journal, key)
    assert rec["phase"] == "committing" and "sha" not in rec

    poll = _poll(key)

    assert poll["land_record"]["verdict"] == "committed"
    assert poll["land_record"]["sha"] == _head(repo)
    assert poll["land_record"]["retry"]["eligible"] is False


def test_killed_before_the_commit_polls_not_committed_with_an_exact_retry_that_lands(repo, ctx):
    store, key, journal, _claims, gate, spawn = ctx
    base = _head(repo)
    params = _params()
    proc = spawn("before-commit", params)
    _wait_reached(gate, proc)
    assert _record(journal, key)["phase"] == "committing"
    _kill(store, key, proc)

    poll = _poll(key)

    assert _head(repo) == base
    assert poll["state"] == dispatch_ack.STATE_FINISHED
    land = poll["land_record"]
    assert land["verdict"] == "not_committed" and land["base"] == base
    assert land["retry"]["eligible"] is True
    tokens = shlex.split(land["retry"]["command"])
    assert tokens[:2] == ["coordinator-invoke", _METHOD]
    assert json.loads(tokens[2]) == params
    rerun = commit_v2._handler(json.loads(tokens[2]), repo_root=repo / ".git")
    assert rerun["committed"] is True and rerun["sha"] == _head(repo) != base


def test_a_live_worker_is_inconclusive_with_no_retry_even_once_git_shows_the_commit(repo, ctx):
    store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("after-commit", _params())
    _wait_reached(gate, proc)
    assert _head(repo) != _git(repo, "rev-parse", "HEAD~1")

    live = _poll(key)

    assert live["state"] == dispatch_ack.STATE_EXECUTING
    land = live["land_record"]
    assert land["verdict"] == "inconclusive"
    assert land["retry"]["eligible"] is False
    assert "worker_end" in land["retry"]["settles_on"] and "worker_end" in land["settles_on"]
    assert "sha" not in land

    _kill(store, key, proc)
    settled = _poll(key)

    assert settled["land_record"]["verdict"] == "committed"
    assert settled["land_record"]["sha"] == _head(repo)


def test_a_live_worker_before_the_commit_never_offers_a_retry(repo, ctx):
    _store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("before-commit", _params())
    _wait_reached(gate, proc)

    live = _poll(key)

    assert live["land_record"]["verdict"] == "inconclusive"
    assert live["land_record"]["retry"]["eligible"] is False
    assert "command" not in live["land_record"]["retry"]
    assert "worker_end" in live["land_record"]["retry"]["settles_on"]


def test_an_unrelated_commit_is_never_read_as_the_attempts_landing(repo, ctx):
    store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("before-commit", _params())
    _wait_reached(gate, proc)
    _kill(store, key, proc)
    (repo / "other.txt").write_text("o\n", encoding="utf-8")
    _git(repo, "add", "--", "other.txt")
    _git(repo, "commit", "-q", "-m", "unrelated peer commit")
    unrelated = _head(repo)

    land = _poll(key)["land_record"]

    assert land["verdict"] == "not_committed"
    assert land.get("sha") != unrelated


def test_an_unrelated_commit_without_an_attempt_id_is_inconclusive_and_closed(repo, ctx):
    store, key, journal, _claims, gate, spawn = ctx
    proc = spawn("before-commit", _params(message="change a, no trailer"))
    _wait_reached(gate, proc)
    _kill(store, key, proc)
    assert "attempt_id" not in _record(journal, key)
    (repo / "other.txt").write_text("o\n", encoding="utf-8")
    _git(repo, "add", "--", "other.txt")
    _git(repo, "commit", "-q", "-m", "unrelated peer commit")

    poll = _poll(key)

    land = poll["land_record"]
    assert land["verdict"] == "inconclusive"
    assert land["retry"]["eligible"] is False
    assert land["settles_on"] and "attributable_commit" in land["settles_on"]
    assert "sha" not in land
    assert poll["state"] != dispatch_ack.STATE_FINISHED


def test_a_rewritten_base_cannot_be_searched_and_stays_inconclusive(repo, ctx):
    store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("before-commit", _params())
    _wait_reached(gate, proc)
    _kill(store, key, proc)
    _git(repo, "commit", "-q", "--amend", "-m", "rewritten seed", "--allow-empty")

    land = _poll(key)["land_record"]

    assert land["verdict"] == "inconclusive"
    assert land["retry"]["eligible"] is False
    assert "attributable_commit" in land["settles_on"]


def test_an_unreadable_repo_is_inconclusive_not_not_committed(repo, ctx, tmp_path):
    store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("before-commit", _params())
    _wait_reached(gate, proc)
    _kill(store, key, proc)
    moved = tmp_path / "repo-moved"
    repo.rename(moved)

    land = _poll(key)["land_record"]

    assert land["verdict"] == "inconclusive"
    assert land["retry"]["eligible"] is False


def test_a_surviving_writer_child_holds_the_verdict_open_until_it_ends(repo, ctx):
    store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("after-commit-surviving-child", _params())
    _wait_reached(gate, proc)
    child = psutil.Process(int((gate / _CHILD_PID).read_text(encoding="ascii")))
    _kill(store, key, proc)
    assert child.is_running()

    held = _poll(key)["land_record"]

    assert held["verdict"] == "inconclusive"
    assert held["retry"]["eligible"] is False and "worker_end" in held["retry"]["settles_on"]

    (gate / _CHILD_RELEASE).write_text("1", encoding="ascii")
    child.wait(timeout=30)
    settled = _poll(key)["land_record"]

    assert settled["verdict"] == "committed" and settled["sha"] == _head(repo)


def test_a_kill_between_two_landings_carries_the_landed_sha_and_closes_the_retry(repo, ctx):
    store, key, journal, _claims, gate, spawn = ctx
    (repo / "state" / "n.txt").write_text("n2\n", encoding="utf-8")
    base = _head(repo)
    proc = spawn("second-landing", _params(paths=["a.txt", "state/n.txt"]))
    _wait_reached(gate, proc)
    first = _head(repo)
    assert first != base
    _kill(store, key, proc)
    assert _record(journal, key)["committed_shas"] == [first]

    poll = _poll(key)

    land = poll["land_record"]
    assert land["committed_shas"] == [first]
    assert land["verdict"] == "not_committed"
    assert land["retry"]["eligible"] is False
    assert "command" not in land["retry"]
    assert "earlier groups already landed" in land["retry"]["reason"]
    assert _head(repo) == first


def test_the_kill_helper_stamps_a_writers_probe_and_leaves_no_worker_running(repo, ctx):
    store, key, _journal, _claims, gate, spawn = ctx
    proc = spawn("after-commit", _params())
    _wait_reached(gate, proc)
    pid: Optional[int] = proc.pid
    _kill(store, key, proc)

    assert not psutil.pid_exists(pid) or proc.poll() is not None
    assert store._status_in_memory(key)["worker_alive"] is False


if __name__ == "__main__":
    _worker_main()
