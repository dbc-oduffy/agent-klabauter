"""A mutating op writes an on-disk intent before it is submitted to the pool, its pool worker journals
the outcome itself, and a successor engine resolves every intent a killed engine left open to
`landed`, `aborted-before-effect` or `needs-reconcile`, so a same-key retry never double-applies."""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import dispatch_ack, server, telemetry
from coordinator_core.warm.caller_context import CallerContext

pytestmark = pytest.mark.complete

_MUTATING = "dispatch.ask_stage"
_HEAD_A = "a" * 40
_HEAD_B = "b" * 40
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_repo(root: Path, sha: str = _HEAD_A) -> Path:
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "refs" / "heads" / "main").write_text(sha + "\n", encoding="utf-8")
    return root


def _advance(repo: Path, sha: str) -> None:
    (repo / ".git" / "refs" / "heads" / "main").write_text(sha + "\n", encoding="utf-8")


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


_CHILD = r"""
import concurrent.futures, sys, threading, time, types
from pathlib import Path
from coordinator_core.warm import dispatch_ack, server, telemetry

svc = Path(sys.argv[1]); repo = sys.argv[2]; key = sys.argv[3]


class V:
    server_sha = "deadbeef"
    def is_skewed(self, t): return False
    def is_token_skewed(self, t): return False


class Pool(concurrent.futures.ThreadPoolExecutor):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._pending_work_items = {}


def body(msg, caller):
    time.sleep(600)


server._pool_dispatch_worker_body = body
server._withdrawal_deadline_secs = lambda method, msg: 600.0
telemetry.flush_requests = lambda *a, **k: None
ctx = server._ServerContext(name="pipe-kill", sid="sid-kill", version_state=V(), engine_root=svc)
ctx._claim_dir = svc / "claims"
ctx._claim_dir.mkdir(parents=True, exist_ok=True)
ctx._stall_dir = svc / "stall"
ctx._dispatch_pool = Pool(max_workers=4)
ctx._ensure_dispatch_pool = lambda: ctx._dispatch_pool
msg = {"jsonrpc": "2.0", "id": 1, "method": "dispatch.ask_stage", "params": {}, "_caller_cwd": repo}
ctx._pool_dispatch_untimed(msg, dispatch_key=key)
"""


def _await(predicate, secs: float = 20.0) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _rig_inprocess(tmp_path: Path, monkeypatch, body):
    monkeypatch.setattr(server, "_pool_dispatch_worker_body", body)
    monkeypatch.setattr(server, "_withdrawal_deadline_secs", lambda _m, _msg: 20.0)
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    ctx = server._ServerContext(
        name="pipe-intent", sid="sid-intent", version_state=_VersionState(), engine_root=tmp_path
    )
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._stall_dir = tmp_path / "stall"

    class _Pool(concurrent.futures.ThreadPoolExecutor):
        _pending_work_items: dict = {}

    pool = _Pool(max_workers=4)
    ctx._dispatch_pool = pool
    ctx._ensure_dispatch_pool = lambda: pool
    return ctx, pool


def test_intent_exists_before_the_worker_runs_and_the_worker_journals_its_own_outcome(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path / "repo")
    running = threading.Event()
    release = threading.Event()

    def _body(msg, caller):
        running.set()
        release.wait(20)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": True}}

    ctx, pool = _rig_inprocess(tmp_path, monkeypatch, _body)
    key = dispatch_ack.mint_key()
    journal = dispatch_ack.journal_dir_beside(ctx._claim_dir)
    out: list = []
    msg = {"jsonrpc": "2.0", "id": 7, "method": _MUTATING, "params": {}, "_caller_cwd": str(repo)}
    caller = CallerContext(
        plugin_root=None, cwd=str(repo), session_id="sess-owner", agent_id=None, pid=None
    )
    thread = threading.Thread(
        target=lambda: out.append(ctx._pool_dispatch_untimed(msg, caller=caller, dispatch_key=key)), daemon=True
    )
    thread.start()
    try:
        assert running.wait(20)
        intent = dispatch_ack.read_pool_intent(journal, key)
        assert intent is not None, "no intent was journaled before the op reached the pool"
        assert intent["method"] == _MUTATING
        assert intent["pid"] == os.getpid()
        assert intent["head"] == _HEAD_A
        assert intent["params_digest"] == dispatch_ack.params_digest({})
        assert intent["request_id"] == 7
        assert intent["session_id"] == "sess-owner"
        assert dispatch_ack.read_outcome(journal, key) is None
    finally:
        release.set()
    thread.join(20)
    pool.shutdown(wait=False, cancel_futures=True)
    assert out and out[0].get("result") == {"ok": True}
    outcome = dispatch_ack.read_outcome(journal, key)
    assert outcome is not None and outcome["outcome"] == dispatch_ack.OUTCOME_RESULT


def test_a_compute_only_or_keyless_op_writes_no_intent(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path / "repo")
    ctx, pool = _rig_inprocess(
        tmp_path, monkeypatch, lambda msg, caller: {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    )
    journal = dispatch_ack.journal_dir_beside(ctx._claim_dir)
    try:
        ctx._pool_dispatch_untimed(
            {"jsonrpc": "2.0", "id": 1, "method": _MUTATING, "params": {}, "_caller_cwd": str(repo)}
        )
        assert not os.path.isdir(journal) or not list(Path(journal).rglob("*.intent.json"))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _killed_engine(tmp_path: Path):
    """Run a real engine process whose op sits in `_pool_dispatch_untimed` awaiting its pool result,
    then SIGKILL it; return (svc, repo, key)."""
    svc = tmp_path / "svc"
    svc.mkdir()
    repo = _make_repo(tmp_path / "repo")
    key = dispatch_ack.mint_key()
    env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(svc), str(repo), key],
        cwd=str(_REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    journal = dispatch_ack.journal_dir_beside(svc / "claims")
    try:
        assert _await(lambda: dispatch_ack.read_pool_intent(journal, key) is not None), "engine never journaled"
        assert dispatch_ack.read_outcome(journal, key) is None
    finally:
        proc.kill()
        proc.wait(20)
    return svc, repo, key, journal


def test_killed_engine_op_reconciles_to_aborted_before_effect_and_a_retry_cannot_reapply(tmp_path):
    svc, repo, key, journal = _killed_engine(tmp_path)
    store = dispatch_ack.AckStore(boot_ns=dispatch_ack.mint_ns_of(key) + 10**9, journal_dir=journal)

    resolved = dict(dispatch_ack.reconcile_open_intents(journal))
    assert resolved[key]["verdict"] == dispatch_ack.RESOLUTION_ABORTED

    answer = store.status(key)
    assert answer["state"] == dispatch_ack.STATE_NOT_RECEIVED
    assert answer["reconciled"]["verdict"] == dispatch_ack.RESOLUTION_ABORTED
    assert store.admit(key, _MUTATING) is False, "a same-key retry must not be admitted to run again"


def test_killed_engine_op_whose_head_moved_is_needs_reconcile_and_the_poll_is_typed(tmp_path):
    svc, repo, key, journal = _killed_engine(tmp_path)
    _advance(repo, _HEAD_B)
    store = dispatch_ack.AckStore(boot_ns=dispatch_ack.mint_ns_of(key) + 10**9, journal_dir=journal)

    answer = store.status(key)
    assert answer["state"] == dispatch_ack.STATE_UNKNOWABLE
    assert answer["reconciled"]["verdict"] == dispatch_ack.RESOLUTION_NEEDS_RECONCILE
    assert store.admit(key, _MUTATING) is False


def test_a_mintless_key_is_admitted_once_then_refused_in_flight_and_after_restart(tmp_path):
    journal = tmp_path / "journal"
    journal.mkdir()
    key = "plainkey-no-mint"
    assert dispatch_ack.mint_ns_of(key) is None
    store = dispatch_ack.AckStore(journal_dir=journal)

    assert store.admit(key, _MUTATING) is True, "no intent yet: the first submit is admitted"
    assert dispatch_ack.record_pool_intent(journal, key, _MUTATING) is True
    assert store.admit(key, _MUTATING) is False, "a live owner's re-submit is refused in flight"

    restarted = dispatch_ack.AckStore(journal_dir=journal)
    assert restarted.admit(key, _MUTATING) is False, "a journaled intent marks a replay after restart"


def test_killed_engine_op_whose_worker_journaled_a_result_is_landed(tmp_path):
    svc, repo, key, journal = _killed_engine(tmp_path)
    assert dispatch_ack.record_outcome(journal, key, dispatch_ack.OUTCOME_RESULT, result={"sha": "c" * 40})

    resolved = dict(dispatch_ack.reconcile_open_intents(journal))
    assert resolved[key]["verdict"] == dispatch_ack.RESOLUTION_LANDED
    answer = dispatch_ack.AckStore(boot_ns=dispatch_ack.mint_ns_of(key) + 10**9, journal_dir=journal).status(key)
    assert answer["state"] == dispatch_ack.STATE_FINISHED and answer["outcome"] == dispatch_ack.OUTCOME_RESULT


def test_a_committed_land_record_resolves_landed_with_its_sha(tmp_path):
    svc, repo, key, journal = _killed_engine(tmp_path)
    _advance(repo, _HEAD_B)
    dispatch_ack.record_land_intent(journal, key, {"phase": "committing", "repo_root": str(repo)})

    resolution = dispatch_ack.reconcile_intent(
        journal, key, resolve_land=lambda rec: {"verdict": "committed", "sha": _HEAD_B}
    )
    assert resolution["verdict"] == dispatch_ack.RESOLUTION_LANDED and resolution["sha"] == _HEAD_B


def test_a_land_record_mid_commit_with_an_unmoved_head_is_not_aborted(tmp_path):
    svc, repo, key, journal = _killed_engine(tmp_path)
    dispatch_ack.record_land_intent(journal, key, {"phase": "committing", "repo_root": str(repo)})

    resolution = dispatch_ack.reconcile_intent(journal, key)
    assert resolution["verdict"] == dispatch_ack.RESOLUTION_NEEDS_RECONCILE


def test_an_intent_of_a_live_engine_is_never_resolved(tmp_path):
    journal = str(tmp_path / "ack-journal")
    key = dispatch_ack.mint_key()
    repo = _make_repo(tmp_path / "repo")
    assert dispatch_ack.record_pool_intent(journal, key, _MUTATING, repo_root=repo, head=_HEAD_A)

    assert dispatch_ack.reconcile_intent(journal, key) is None
    assert dispatch_ack.reconcile_open_intents(journal) == []
    assert dispatch_ack.read_resolution(journal, key) is None


def test_a_dead_owner_with_no_repo_to_read_is_needs_reconcile(tmp_path):
    journal = str(tmp_path / "ack-journal")
    key = dispatch_ack.mint_key()
    assert dispatch_ack.record_pool_intent(journal, key, _MUTATING)

    resolution = dispatch_ack.reconcile_intent(journal, key, owner_alive=lambda _intent: False)
    assert resolution["verdict"] == dispatch_ack.RESOLUTION_NEEDS_RECONCILE


def test_boot_reconcile_resolves_open_intents_through_the_server_entry(tmp_path, monkeypatch):
    svc = tmp_path / "svc"
    journal = dispatch_ack.journal_dir_under(svc)
    repo = _make_repo(tmp_path / "repo")
    key = dispatch_ack.mint_key()
    dead = subprocess.Popen(
        [sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    dead.wait(20)
    path = dispatch_ack._write_path(journal, key, dispatch_ack._INTENT_SUFFIX)
    assert dispatch_ack._write_json(
        journal,
        path,
        {"method": _MUTATING, "pid": dead.pid, "pid_start": None, "repo_root": str(repo), "head": _HEAD_A},
    )
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda *_a, **_k: svc)

    server._reconcile_open_intents(tmp_path)

    resolution = dispatch_ack.read_resolution(journal, key)
    assert resolution is not None and resolution["verdict"] == dispatch_ack.RESOLUTION_ABORTED


def test_reconcile_reports_each_verdict_to_its_owner_session_without_running_the_op(tmp_path):
    journal = str(tmp_path / "ack-journal")
    repo = _make_repo(tmp_path / "repo")
    mine, other, done = (dispatch_ack.mint_key() for _ in range(3))
    digest = dispatch_ack.params_digest({"m": "x"})
    for key, sid in ((mine, "sess-a"), (other, "sess-b"), (done, "sess-a")):
        assert dispatch_ack.record_pool_intent(
            journal, key, _MUTATING, repo_root=repo, head=_HEAD_A, digest=digest, request_id=5, session_id=sid
        )
    assert dispatch_ack.record_outcome(journal, done, dispatch_ack.OUTCOME_RESULT, result={"ok": True})

    resolved = dict(dispatch_ack.reconcile_open_intents(journal, owner_alive=lambda _i: False))

    assert resolved[mine]["verdict"] == dispatch_ack.RESOLUTION_ABORTED
    assert resolved[done]["verdict"] == dispatch_ack.RESOLUTION_LANDED
    seen = dict(dispatch_ack.resolutions_for_session(journal, "sess-a"))
    assert set(seen) == {mine, done}
    assert seen[mine]["params_digest"] == digest and seen[mine]["request_id"] == 5
    assert set(dict(dispatch_ack.resolutions_for_session(journal, "sess-b"))) == {other}
    assert dispatch_ack.resolutions_for_session(journal, "sess-none") == []
    assert dispatch_ack.read_outcome(journal, done)["outcome"] == dispatch_ack.OUTCOME_RESULT


def test_the_poll_names_the_owner_session_in_the_reconciled_verdict(tmp_path):
    journal = str(tmp_path / "ack-journal")
    repo = _make_repo(tmp_path / "repo")
    key = dispatch_ack.mint_key()
    assert dispatch_ack.record_pool_intent(
        journal, key, _MUTATING, repo_root=repo, head=_HEAD_A, request_id="r1", session_id="sess-a"
    )
    dispatch_ack.reconcile_intent(journal, key, owner_alive=lambda _i: False)
    store = dispatch_ack.AckStore(boot_ns=dispatch_ack.mint_ns_of(key) + 10**9, journal_dir=journal)
    answer = store.status(key)
    assert answer["reconciled"]["session_id"] == "sess-a" and answer["reconciled"]["request_id"] == "r1"


def test_git_head_sha_reads_a_plain_a_packed_and_a_detached_head(tmp_path):
    repo = _make_repo(tmp_path / "plain")
    assert dispatch_ack.git_head_sha(repo / "sub" / "dir") == _HEAD_A
    (repo / ".git" / "refs" / "heads" / "main").unlink()
    (repo / ".git" / "packed-refs").write_text(f"# pack\n{_HEAD_B} refs/heads/main\n", encoding="utf-8")
    assert dispatch_ack.git_head_sha(repo) == _HEAD_B
    (repo / ".git" / "HEAD").write_text(_HEAD_A + "\n", encoding="utf-8")
    assert dispatch_ack.git_head_sha(repo) == _HEAD_A
