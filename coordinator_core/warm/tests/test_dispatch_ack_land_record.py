from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.warm import dispatch_ack, dispatch_fence

BOOT = 1_000_000
KEY = "1-0-1000100"


def _lost_store(tmp_path, resolver=None):
    store = dispatch_ack.AckStore(boot_ns=BOOT, journal_dir=str(tmp_path))
    store.admit(KEY, "dispatch.land_run")
    store.stamp(KEY, dispatch_ack.OUTCOME_WORKER_LOST)
    if resolver is not None:
        store.set_land_resolver(resolver)
    return store


def test_record_roundtrip_and_phase_overwrite(tmp_path: Path) -> None:
    assert dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "claimed"}) is True
    assert dispatch_ack.read_land_intent(tmp_path, KEY) == {"phase": "claimed"}
    assert dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "committed", "sha": "abc"}) is True
    assert dispatch_ack.read_land_intent(tmp_path, KEY) == {"phase": "committed", "sha": "abc"}
    assert not [n for n in os.listdir(tmp_path) if n.endswith(".tmp")]


def test_record_never_raises_on_bad_input(tmp_path: Path) -> None:
    assert dispatch_ack.record_land_intent(tmp_path, "../evil", {"a": 1}) is False
    assert dispatch_ack.record_land_intent(None, KEY, {"a": 1}) is False
    assert dispatch_ack.record_land_intent(tmp_path, KEY, {"a": object()}) is False
    assert dispatch_ack.read_land_intent(tmp_path, KEY) is None


def test_no_record_answers_as_at_head_and_resolver_not_called(tmp_path: Path) -> None:
    calls = []
    store = _lost_store(tmp_path, resolver=lambda rec: calls.append(rec))
    assert store.status(KEY) == {"state": dispatch_ack.STATE_UNKNOWABLE, "reason": "worker-lost"}
    assert calls == []


def test_committed_verdict_finishes_with_sha(tmp_path: Path) -> None:
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "committed"})
    store = _lost_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "deadbeef"})
    assert store.status(KEY) == {
        "state": dispatch_ack.STATE_FINISHED,
        "outcome": dispatch_ack.OUTCOME_RESULT,
        "land_record": {"verdict": "committed", "sha": "deadbeef"},
    }


def test_never_ran_verdict_is_not_received(tmp_path: Path) -> None:
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "claimed"})
    store = _lost_store(tmp_path, lambda rec: {"verdict": "never-ran"})
    assert store.status(KEY) == {
        "state": dispatch_ack.STATE_NOT_RECEIVED,
        "outcome": dispatch_ack.OUTCOME_NOT_DISPATCHED,
        "land_record": {"verdict": "never-ran"},
    }


@pytest.mark.parametrize("resolver", [None, lambda rec: None, lambda rec: 1 / 0, lambda rec: {"verdict": "?"}])
def test_unresolvable_record_keeps_unknowable(tmp_path: Path, resolver) -> None:
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "committing"})
    store = _lost_store(tmp_path, resolver)
    assert store.status(KEY) == {
        "state": dispatch_ack.STATE_UNKNOWABLE,
        "reason": "worker-lost",
        "land_record": {"verdict": "unresolved"},
    }


def test_resolver_receives_the_record(tmp_path: Path) -> None:
    seen = []
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "claimed", "run_id": "r1"})
    _lost_store(tmp_path, lambda rec: seen.append(rec) or {"verdict": "never-ran"}).status(KEY)
    assert seen == [{"phase": "claimed", "run_id": "r1"}]


def test_live_executing_never_consults_record(tmp_path: Path) -> None:
    calls = []
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "committing"})
    store = dispatch_ack.AckStore(boot_ns=BOOT, journal_dir=str(tmp_path))
    store.set_land_resolver(lambda rec: calls.append(rec))
    store.admit(KEY, "dispatch.land_run")
    assert store.status(KEY) == {"state": dispatch_ack.STATE_EXECUTING}
    assert calls == []


def test_journaled_outcome_wins_over_record(tmp_path: Path) -> None:
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "claimed"})
    dispatch_ack.record_outcome(tmp_path, KEY, dispatch_ack.OUTCOME_RESULT, result={"ok": 1})
    store = _lost_store(tmp_path, lambda rec: {"verdict": "never-ran"})
    answer = store.status(KEY)
    assert answer["state"] == dispatch_ack.STATE_FINISHED and answer["journaled"] is True


def test_prune_sweeps_old_land_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_ack, "_start_retention", lambda _dir: None)
    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "claimed"})
    (path,) = tmp_path.rglob(f"{KEY}.land.json")
    expired = tmp_path / dispatch_ack._bucket_name(time.time() - dispatch_ack.JOURNAL_RETAIN_SECS - 2 * 86400)
    expired.mkdir()
    path = path.replace(expired / path.name)
    dispatch_ack.prune_journal(tmp_path)
    assert not path.exists()


def test_current_dispatch_follows_hold_and_release(tmp_path: Path) -> None:
    dispatch_fence.release()
    assert dispatch_fence.current_dispatch() is None
    dispatch_fence.hold(str(tmp_path), KEY)
    try:
        assert dispatch_fence.current_dispatch() == (str(tmp_path), KEY)
    finally:
        dispatch_fence.release()
    assert dispatch_fence.current_dispatch() is None


SC_RECORD = {
    "kind": "safe_commit",
    "phase": "committing",
    "base": "b" * 40,
    "attempt_id": "att-1",
    "repo_root": str(Path(__file__).parent),
    "retry_params": {"paths": ["a.py"], "message": "m"},
}


def _commit_store(tmp_path, resolver, *, probe=None, record=SC_RECORD):
    """A store whose commit-class `KEY` was killed at its deadline; `probe` is the worker's liveness (None: still admitted)."""
    dispatch_ack.record_land_intent(tmp_path, KEY, dict(record))
    store = dispatch_ack.AckStore(boot_ns=BOOT, journal_dir=str(tmp_path))
    store.set_land_resolver(resolver)
    store.admit(KEY, "ceremony.commit_v2")
    if probe is not None:
        store.stamp_killing(KEY, None, probe, writers_ended=lambda: True)
    return store


def test_safe_commit_kind_constant_matches_land_intent() -> None:
    from coordinator_core.ops.dispatch_emit import land_intent

    assert dispatch_ack.LAND_KIND_SAFE_COMMIT == land_intent.KIND_SAFE_COMMIT


def test_safe_commit_committed_finishes_with_sha_and_closed_retry(tmp_path: Path) -> None:
    store = _commit_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "cafe"}, probe=lambda: False)
    answer = store.status(KEY)
    assert answer["state"] == dispatch_ack.STATE_FINISHED
    assert answer["outcome"] == dispatch_ack.OUTCOME_RESULT
    assert answer["land_record"] == {
        "verdict": "committed",
        "sha": "cafe",
        "retry": {"eligible": False, "reason": "already committed"},
    }


def test_safe_commit_not_committed_with_ended_worker_offers_exact_retry(tmp_path: Path) -> None:
    verdict = {"verdict": "not_committed", "base": SC_RECORD["base"], "attempt_id": "att-1"}
    answer = _commit_store(tmp_path, lambda rec: verdict, probe=lambda: False).status(KEY)
    assert answer["state"] == dispatch_ack.STATE_FINISHED
    assert "outcome" not in answer
    land = answer["land_record"]
    assert land["verdict"] == "not_committed"
    assert land["retry"]["eligible"] is True
    assert land["retry"]["command"].startswith("coordinator-invoke ceremony.commit_v2 ")
    assert '"message": "m"' in land["retry"]["command"]
    assert "Attempt-Id att-1" in land["retry"]["gate"]


def test_safe_commit_not_committed_while_worker_alive_is_inconclusive(tmp_path: Path) -> None:
    calls = []
    answer = _commit_store(
        tmp_path, lambda rec: calls.append(rec) or {"verdict": "not_committed"}, probe=lambda: True
    ).status(KEY)
    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    land = answer["land_record"]
    assert land["verdict"] == "inconclusive"
    assert land["retry"]["eligible"] is False
    assert "worker_end" in land["retry"]["settles_on"] and "worker_end" in land["settles_on"]
    assert calls == []


def test_safe_commit_unanswerable_probe_reads_alive(tmp_path: Path) -> None:
    def probe() -> bool:
        raise OSError("cannot answer")

    answer = _commit_store(tmp_path, lambda rec: {"verdict": "not_committed"}, probe=probe).status(KEY)
    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    assert answer["land_record"]["retry"]["eligible"] is False


def test_non_commit_class_raising_probe_still_reads_dead(tmp_path: Path) -> None:
    def probe() -> bool:
        raise OSError("cannot answer")

    dispatch_ack.record_land_intent(tmp_path, KEY, {"phase": "committing"})
    store = dispatch_ack.AckStore(boot_ns=BOOT, journal_dir=str(tmp_path))
    store.admit(KEY, "dispatch.land_run")
    store.stamp_killing(KEY, None, probe)
    assert store.status(KEY)["state"] == dispatch_ack.STATE_UNKNOWABLE


@pytest.mark.parametrize(
    "resolver",
    [None, lambda rec: None, lambda rec: 1 / 0, lambda rec: {"verdict": "?"}, lambda rec: {"verdict": "inconclusive"}],
)
def test_safe_commit_unattributable_is_inconclusive_never_bare_unknowable(tmp_path: Path, resolver) -> None:
    answer = _commit_store(tmp_path, resolver, probe=lambda: False).status(KEY)
    assert answer["state"] == dispatch_ack.STATE_UNKNOWABLE
    land = answer["land_record"]
    assert land["verdict"] == "inconclusive"
    assert land["retry"] == {"eligible": False, "settles_on": ["attributable_commit"]}


def test_safe_commit_live_executing_gains_inconclusive_without_resolving(tmp_path: Path) -> None:
    calls = []
    answer = _commit_store(tmp_path, lambda rec: calls.append(rec)).status(KEY)
    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    assert answer["land_record"]["verdict"] == "inconclusive"
    assert answer["land_record"]["retry"] == {"eligible": False, "settles_on": ["worker_end", "attributable_commit"]}
    assert calls == []


def test_safe_commit_abandoned_writer_keeps_visible_commit_inconclusive(tmp_path: Path) -> None:
    calls = []
    store = _commit_store(tmp_path, lambda rec: calls.append(rec) or {"verdict": "committed", "sha": "cafe"})
    store.mark_withdrawn(KEY)

    answer = store.status(KEY)
    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    assert answer["withdrawn"] is True
    assert answer["land_record"]["verdict"] == "inconclusive"
    assert answer["land_record"]["retry"] == {
        "eligible": False,
        "settles_on": ["worker_end", "attributable_commit"],
    }
    assert calls == []

    descendants_ended = False
    store.stamp_killing(KEY, None, lambda: False, writers_ended=lambda: descendants_ended)
    assert store.status(KEY)["land_record"]["verdict"] == "inconclusive"
    assert calls == []
    descendants_ended = True
    assert store.status(KEY)["land_record"]["verdict"] == "committed"


def test_safe_commit_worker_exit_alone_does_not_prove_retry_safe(tmp_path: Path) -> None:
    store = _commit_store(tmp_path, lambda rec: {"verdict": "not_committed"})
    store.stamp_killing(KEY, None, lambda: False)
    assert store.status(KEY)["land_record"]["retry"] == {
        "eligible": False,
        "settles_on": ["worker_end", "attributable_commit"],
    }


def test_safe_commit_journal_prevents_never_received_answer_after_memory_loss(tmp_path: Path) -> None:
    dispatch_ack.record_land_intent(tmp_path, KEY, SC_RECORD)
    store = dispatch_ack.AckStore(boot_ns=BOOT, journal_dir=str(tmp_path))
    answer = store.status(KEY)
    assert answer["state"] == dispatch_ack.STATE_UNKNOWABLE
    assert answer["land_record"]["retry"]["eligible"] is False


def test_safe_commit_multi_group_carries_committed_shas(tmp_path: Path) -> None:
    verdict = {"verdict": "not_committed", "base": "b", "committed_shas": ["s1"]}
    answer = _commit_store(tmp_path, lambda rec: verdict, probe=lambda: False).status(KEY)
    assert answer["land_record"]["committed_shas"] == ["s1"]


def test_safe_commit_journaled_outcome_still_wins(tmp_path: Path) -> None:
    dispatch_ack.record_outcome(tmp_path, KEY, dispatch_ack.OUTCOME_RESULT, result={"ok": 1})
    answer = _commit_store(tmp_path, lambda rec: {"verdict": "not_committed"}, probe=lambda: False).status(KEY)
    assert answer["journaled"] is True and "land_record" not in answer


def test_server_writers_ended_probe_waits_for_a_surviving_child(tmp_path: Path) -> None:
    """The probe the accept process hands `stamp_killing` stays False while a worker descendant lives."""
    import subprocess
    import sys

    from coordinator_core.warm import server

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        probe = server._writers_ended_probe(os.getpid())
        assert probe() is False
        child.kill()
        child.wait(timeout=10)
        assert probe() is True
    finally:
        child.kill()
    assert server._writers_ended_probe(None)() is False


def test_server_writers_ended_probe_stays_closed_for_a_worker_dead_at_stamp() -> None:
    """A worker pid with no process (psutil.NoSuchProcess at snapshot) never reads as ended."""
    import subprocess
    import sys

    from coordinator_core.warm import server

    done = subprocess.Popen(
        [sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    done.wait(timeout=30)
    probe = server._writers_ended_probe(done.pid)
    assert probe() is False


def test_safe_commit_visible_commit_stays_inconclusive_until_descendants_end(tmp_path: Path) -> None:
    """R2: positive git evidence while a writer may still write is inconclusive, then settles."""
    store = _commit_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "cafe"})
    ended = [False]
    store.stamp_killing(KEY, None, lambda: False, writers_ended=lambda: ended[0])
    held = store.status(KEY)["land_record"]
    assert held["verdict"] == "inconclusive" and held["retry"]["eligible"] is False
    ended[0] = True
    assert store.status(KEY)["land_record"]["verdict"] == "committed"


def _restarted_store(tmp_path, resolver):  # noqa: D103
    """A fresh engine over the same journal: no in-memory record for `KEY`."""
    store = dispatch_ack.AckStore(boot_ns=BOOT + 1, journal_dir=str(tmp_path))
    store.set_land_resolver(resolver)
    return store


def test_safe_commit_terminal_result_persists_across_restart(tmp_path: Path) -> None:
    verdict = {"verdict": "not_committed", "base": SC_RECORD["base"], "attempt_id": "att-1"}
    first = _commit_store(tmp_path, lambda rec: verdict, probe=lambda: False).status(KEY)["land_record"]
    assert first["retry"]["eligible"] is True
    calls = []
    again = _restarted_store(tmp_path, lambda rec: calls.append(rec) or {"verdict": "inconclusive"}).status(KEY)
    assert calls == []
    assert again["state"] == dispatch_ack.STATE_FINISHED
    assert again["land_record"] == first


def test_safe_commit_committed_persists_and_closes_retry_after_restart(tmp_path: Path) -> None:
    _commit_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "cafe"}, probe=lambda: False).status(KEY)
    again = _restarted_store(tmp_path, lambda rec: None).status(KEY)
    assert again["state"] == dispatch_ack.STATE_FINISHED
    assert again["land_record"]["verdict"] == "committed" and again["land_record"]["sha"] == "cafe"
    assert again["land_record"]["retry"]["eligible"] is False


def test_safe_commit_unended_writer_persists_nothing(tmp_path: Path) -> None:
    store = _commit_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "cafe"})
    store.stamp_killing(KEY, None, lambda: False, writers_ended=lambda: False)
    assert store.status(KEY)["land_record"]["verdict"] == "inconclusive"
    assert dispatch_ack.read_terminal(tmp_path, KEY, dispatch_ack.read_land_intent(tmp_path, KEY)) is None


def test_safe_commit_stale_terminal_is_superseded_by_a_later_worker_write(tmp_path: Path) -> None:
    """A not_committed result persisted for one landing never answers once the worker advanced the record."""
    verdict = {"verdict": "not_committed", "base": SC_RECORD["base"], "attempt_id": "att-1"}
    _commit_store(tmp_path, lambda rec: verdict, probe=lambda: False).status(KEY)
    dispatch_ack.record_land_intent(
        tmp_path, KEY, {**SC_RECORD, "phase": "committed", "sha": "f" * 40, "committed_shas": ["f" * 40]}
    )
    answer = _restarted_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "f" * 40}).status(KEY)
    assert answer["land_record"]["verdict"] != "not_committed"
    assert answer["land_record"]["retry"]["eligible"] is False


def test_record_terminal_refuses_when_the_record_moved_on(tmp_path: Path) -> None:
    resolved_from = dict(SC_RECORD)
    dispatch_ack.record_land_intent(tmp_path, KEY, {**SC_RECORD, "phase": "committed", "sha": "f" * 40})
    assert dispatch_ack.record_terminal(tmp_path, KEY, resolved_from, {"verdict": "not_committed"}) is False
    assert dispatch_ack.read_terminal(tmp_path, KEY, resolved_from) is None


def test_safe_commit_retry_gate_closes_when_the_repo_is_gone(tmp_path: Path) -> None:
    gone = {**SC_RECORD, "repo_root": str(tmp_path / "missing")}
    answer = _commit_store(tmp_path, lambda rec: {"verdict": "not_committed"}, probe=lambda: False, record=gone).status(KEY)
    assert answer["land_record"]["verdict"] == "not_committed"
    assert answer["land_record"]["retry"]["eligible"] is False


def test_offline_journal_answer_for_safe_commit_is_inconclusive_with_closed_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import warm_request_status
    from coordinator_core.warm import breadcrumb

    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root: tmp_path)
    journal = dispatch_ack.journal_dir_under(tmp_path)
    dispatch_ack.record_land_intent(journal, KEY, dict(SC_RECORD))
    land = warm_request_status._journal_answer(tmp_path, KEY)["land_record"]
    assert land["verdict"] == "inconclusive"
    assert land["retry"] == {"eligible": False, "settles_on": ["worker_end", "attributable_commit"]}
    dispatch_ack.record_land_intent(journal, KEY, {"kind": "land_run", "phase": "committing"})
    assert warm_request_status._journal_answer(tmp_path, KEY)["land_record"]["verdict"] == "unresolved"
