"""land_resume: one entry per run, claim by rename, bounded attempts and age."""

from __future__ import annotations

import json
import os
import stat
import sys
import time

import pytest

from coordinator_core.ops.dispatch_emit import land_resume as lr
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.warm import breadcrumb
from pathlib import Path

_REAL_CHECKOUT = Path(__file__).resolve().parents[4]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    return tmp_path / "engine"


PARAMS = {"root": "R", "mode": "product"}


@pytest.fixture(autouse=True)
def _root_r_is_a_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "R"
    assert not checkout.resolve().is_relative_to(_REAL_CHECKOUT)
    write_checkout_head(checkout)
    monkeypatch.setitem(PARAMS, "root", str(checkout))


def test_queue_dir_under_runtime_base(root, tmp_path: Path) -> None:
    assert str(lr.queue_dir(root)).startswith(str(tmp_path / "rt"))


def test_enqueue_creates_one_entry_with_fields(root) -> None:
    assert lr.enqueue(root, "run-1", PARAMS, "land_run.commit") is True
    entry = lr.load(root, "run-1")
    assert entry["run_id"] == "run-1"
    assert entry["params"] == PARAMS
    assert entry["attempts"] == 1
    assert entry["last_leg"] == "land_run.commit"
    assert entry["repo_root"] == PARAMS["root"]
    assert "enqueued_at" in entry


def test_second_enqueue_bumps_not_duplicates_or_resets(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "land_run.integrity")
    first = lr.load(root, "run-1")["enqueued_at"]
    assert lr.enqueue(root, "run-1", PARAMS, "land_run.commit") is True
    entry = lr.load(root, "run-1")
    assert entry["attempts"] == 2
    assert entry["last_leg"] == "land_run.commit"
    assert entry["enqueued_at"] == first
    names = [n for n in os.listdir(lr.queue_dir(root)) if n.endswith(lr.PENDING_SUFFIX)]
    assert names == ["run-1.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="posix mode bits")
def test_entry_is_0600(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    mode = stat.S_IMODE(os.stat(lr.queue_dir(root) / "run-1.json").st_mode)
    assert mode == 0o600


def test_unsafe_run_id_refused(root) -> None:
    assert lr.enqueue(root, "../x", PARAMS, "x") is False
    assert lr.enqueue(root, "", PARAMS, "x") is False


def test_empty_queue_next_due_is_none(root) -> None:
    assert lr.next_due(root, time.time()) is None


def test_next_due_claims_by_rename_and_second_drainer_gets_none(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    path = lr.next_due(root, time.time())
    assert path is not None and path.name == "run-1.claimed"
    assert not (lr.queue_dir(root) / "run-1.json").exists()
    assert lr.next_due(root, time.time()) is None


def test_finish_closes_and_blocks_requeue(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    lr.next_due(root, time.time())
    assert lr.finish(root, "run-1", lr.OUTCOME_LANDED) is True
    assert (lr.queue_dir(root) / "run-1.done").exists()
    assert lr.load(root, "run-1") is None
    assert lr.enqueue(root, "run-1", PARAMS, "x") is False
    assert lr.next_due(root, time.time()) is None


def test_enqueue_during_claim_requeues_on_finish(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    lr.next_due(root, time.time())
    assert lr.enqueue(root, "run-1", PARAMS, "land_run.commit") is True
    assert lr.finish(root, "run-1", "deadline") is True
    entry = lr.load(root, "run-1")
    assert entry["attempts"] == 2 and "requeued" not in entry
    assert (lr.queue_dir(root) / "run-1.json").exists()


def test_bump_racing_a_claim_leaves_one_live_entry(root, monkeypatch: pytest.MonkeyPatch) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    real_write = lr._write
    raced = []

    def claim_then_write(path, entry) -> None:
        if not raced and path.name == "run-1.json":
            raced.append(lr.next_due(root, time.time()))
        real_write(path, entry)

    monkeypatch.setattr(lr, "_write", claim_then_write)
    assert lr.enqueue(root, "run-1", PARAMS, "land_run.commit") is True
    monkeypatch.setattr(lr, "_write", real_write)
    assert raced and raced[0] is not None
    directory = lr.queue_dir(root)
    assert not (directory / "run-1.json").exists()
    claimed = lr.read_entry(directory / "run-1.claimed")
    assert claimed["attempts"] == 2 and claimed["requeued"] is True
    assert lr.finish(root, "run-1", "deadline") is True
    assert lr.load(root, "run-1")["attempts"] == 2


def test_stale_claim_of_dead_holder_is_reclaimed(root, monkeypatch: pytest.MonkeyPatch) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    claimed = lr.next_due(root, time.time())
    old = time.time() - lr.CLAIM_STALE_SECS - 10
    os.utime(claimed, (old, old))
    monkeypatch.setattr(lr.record, "pid_state", lambda pid: False)
    again = lr.next_due(root, time.time())
    assert again is not None and again.name == "run-1.claimed"


def test_stale_claim_of_live_or_doubtful_holder_is_kept(root, monkeypatch: pytest.MonkeyPatch) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    claimed = lr.next_due(root, time.time())
    old = time.time() - lr.CLAIM_STALE_SECS - 10
    os.utime(claimed, (old, old))
    for state in (True, None):
        monkeypatch.setattr(lr.record, "pid_state", lambda pid, s=state: s)
        assert lr.next_due(root, time.time()) is None


def test_fresh_claim_is_not_reclaimed(root, monkeypatch: pytest.MonkeyPatch) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    lr.next_due(root, time.time())
    monkeypatch.setattr(lr.record, "pid_state", lambda pid: False)
    assert lr.next_due(root, time.time()) is None


def test_neither_attempts_nor_age_expire_an_entry_but_an_unreadable_one_is() -> None:
    now = 10_000.0
    assert lr.expired({"attempts": 500, "enqueued_at": now}, now) is False
    assert lr.expired({"attempts": 1, "enqueued_at": now - 30 * 86400.0}, now) is False
    assert lr.expired({"attempts": "x", "enqueued_at": now}, now) is True


def test_an_entry_is_resumed_past_the_old_attempt_count_and_age(root) -> None:
    for _ in range(12):
        lr.enqueue(root, "old", PARAMS, "x")
    assert lr.load(root, "old")["attempts"] == 12
    later = time.time() + 30 * 86400.0
    claimed = lr.next_due(root, later)
    assert claimed is not None and claimed.stem == "old"
    assert not (lr.queue_dir(root) / "old.done").exists()


def test_bumps_past_the_free_attempts_back_off_and_log_one_held_notice(root) -> None:
    for _ in range(lr.BACKOFF_FREE_ATTEMPTS + 4):
        lr.enqueue(root, "run-1", PARAMS, "x")
    entry = lr.load(root, "run-1")
    assert entry["not_before"] > time.time()
    assert lr.next_due(root, time.time()) is None
    assert lr.next_due(root, entry["not_before"] + 1.0) is not None
    lines = (lr.queue_dir(root) / lr.LOG_FILENAME).read_text().splitlines()
    assert sum(1 for ln in lines if "state=held" in ln) == 1


def test_log_line_per_state_change(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    lr.enqueue(root, "run-1", PARAMS, "y")
    lr.next_due(root, time.time())
    lr.finish(root, "run-1", lr.OUTCOME_LANDED)
    lines = (lr.queue_dir(root) / lr.LOG_FILENAME).read_text().splitlines()
    states = [ln.split("state=")[1].split()[0] for ln in lines]
    assert states == ["enqueued", "bumped", "claimed", "finished"]


def test_delayed_enqueue_waits_and_does_not_burn_an_attempt(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "step")
    lr.enqueue(root, "run-1", PARAMS, "step", delay_secs=30.0)
    entry = lr.load(root, "run-1")
    assert entry["attempts"] == 1 and entry["not_before"] > time.time()
    assert lr.next_due(root, time.time()) is None
    assert lr.next_due(root, time.time() + 31.0) is not None


def test_an_undelayed_bump_clears_a_pending_wait(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "step", delay_secs=30.0)
    lr.enqueue(root, "run-1", PARAMS, "other")
    assert "not_before" not in lr.load(root, "run-1")
    assert lr.next_due(root, time.time()) is not None


def test_undelayed_enqueue_still_bumps_and_is_due_at_once(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "x")
    lr.enqueue(root, "run-1", PARAMS, "y")
    assert lr.load(root, "run-1")["attempts"] == 2
    assert lr.next_due(root, time.time()) is not None


def test_a_waiting_entry_never_expires_by_age(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "step", delay_secs=30.0)
    assert lr.next_due(root, time.time() + 30 * 86400.0) is not None
    assert not (lr.queue_dir(root) / "run-1.done").exists()


def test_completed_legs_persist_and_a_bump_merges_them(root) -> None:
    assert lr.enqueue(root, "run-1", PARAMS, "land_run.integrity", 0.0, {"reach_gate": {"key": "k1", "summary": {"a": 1}}})
    assert lr.load(root, "run-1")["completed_legs"] == {"reach_gate": {"key": "k1", "summary": {"a": 1}}}

    assert lr.enqueue(root, "run-1", PARAMS, "land_run.commit", 0.0, {"other": {"x": 2}})
    entry = lr.load(root, "run-1")

    assert entry["attempts"] == 2
    assert entry["completed_legs"] == {"reach_gate": {"key": "k1", "summary": {"a": 1}}, "other": {"x": 2}}


def test_a_bump_without_legs_keeps_the_recorded_ones_and_a_plain_entry_has_none(root) -> None:
    lr.enqueue(root, "run-1", PARAMS, "a")
    assert "completed_legs" not in lr.load(root, "run-1")
    lr.enqueue(root, "run-1", PARAMS, "a", 0.0, {"reach_gate": {"key": "k"}})
    lr.enqueue(root, "run-1", PARAMS, "b")
    assert lr.load(root, "run-1")["completed_legs"] == {"reach_gate": {"key": "k"}}


def _malformed(root, run_id: str, repo_root: str) -> None:
    assert lr.enqueue(root, run_id, {"root": repo_root, "mode": "product"}, "x")
    path = lr.queue_dir(root) / (run_id + lr.PENDING_SUFFIX)
    entry = lr.read_entry(path)
    entry["attempts"] = "x"
    lr._write(path, entry)


def _hold(checkout: Path) -> None:
    marker = checkout / ".coordinator-local" / "automatic-recovery.hold"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("held\n", encoding="utf-8")


@pytest.mark.parametrize("state", ["held", "missing", "relative"])
def test_a_parked_entry_never_expires_while_parked_and_ages_again_when_the_root_returns(root, tmp_path, state) -> None:
    checkout = tmp_path / "R"
    repo_root = {"held": str(checkout), "missing": str(tmp_path / "unmounted"), "relative": "R"}[state]
    _malformed(root, "run-1", repo_root)
    if state == "held":
        _hold(checkout)
    assert lr.next_due(root, time.time()) is None
    pending = lr.queue_dir(root) / "run-1.json"
    assert pending.exists() and not (lr.queue_dir(root) / "run-1.done").exists()
    if state == "held":
        (checkout / ".coordinator-local" / "automatic-recovery.hold").unlink()
    elif state == "missing":
        assert not (tmp_path / "unmounted").resolve().is_relative_to(_REAL_CHECKOUT)
        write_checkout_head(tmp_path / "unmounted")
    else:
        return
    assert lr.next_due(root, time.time()) is None
    done = lr.queue_dir(root) / "run-1.done"
    assert done.exists() and lr.read_entry(done)["outcome"] == lr.OUTCOME_EXPIRED


def test_a_parked_notice_is_one_claimed_rewrite_that_leaves_the_entry_pending_and_logged(root, tmp_path) -> None:
    missing = str(tmp_path / "unmounted")
    assert lr.enqueue(root, "run-1", {"root": missing, "mode": "product"}, "x")
    assert lr.next_due(root, time.time()) is None
    assert lr.next_due(root, time.time()) is None
    queue = lr.queue_dir(root)
    assert (queue / "run-1.json").exists() and not (queue / "run-1.claimed").exists()
    log = (queue / lr.LOG_FILENAME).read_text(encoding="utf-8")
    assert log.count("state=held") == 1 and lr.PARKED_NOTE in log
    assert not Path(missing).exists()


def test_a_failed_parked_notice_is_logged_and_the_entry_returns_to_pending(root, tmp_path, monkeypatch) -> None:
    assert lr.enqueue(root, "run-1", {"root": str(tmp_path / "unmounted"), "mode": "product"}, "x")
    monkeypatch.setattr(lr, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert lr.next_due(root, time.time()) is None
    queue = lr.queue_dir(root)
    assert (queue / "run-1.json").exists() and not (queue / "run-1.claimed").exists()
    assert "notice-failed=OSError" in (queue / lr.LOG_FILENAME).read_text(encoding="utf-8")


def test_a_scan_checks_each_distinct_root_once(root, tmp_path, monkeypatch) -> None:
    missing = str(tmp_path / "unmounted")
    for index in range(3):
        assert lr.enqueue(root, "run-%d" % index, {"root": missing, "mode": "product"}, "x")
    calls: list = []
    monkeypatch.setattr(lr, "repo_root_is_checkout", lambda value: calls.append(value) or False)
    assert lr.next_due(root, time.time()) is None
    assert calls == [missing]


def test_an_empty_root_entry_whose_only_halt_record_sits_in_a_held_repo_is_requeued_not_failed(root, tmp_path) -> None:
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import land_leg_record
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.warm import server

    held = tmp_path / "held-repo"
    write_checkout_head(held)
    record = record_dir(held, "run-e") / land_leg_record.FILE_NAME
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("{}", encoding="utf-8")
    _hold(held)
    params = {"root": "", "mode": "product"}
    assert lr.enqueue(None, "run-e", params, "x")
    claimed = lr.next_due(None, time.time())
    assert claimed is not None

    ctx = SimpleNamespace(served_repos=lambda: [held], _pool_dispatch=lambda request: pytest.fail("held"))
    ctx._land_resume_repo = lambda entry: server._ServerContext._land_resume_repo(ctx, entry)
    server._ServerContext._land_resume_attempt(ctx, lr, lr.read_entry(claimed))
    queue = lr.queue_dir(None)
    assert (queue / "run-e.json").exists() and not (queue / "run-e.done").exists()


@pytest.mark.parametrize("hold", ["repo", "run", "unreadable"])
def test_a_landing_waits_under_a_hold_of_its_repo_or_its_run_and_lands_after_it(root, tmp_path, hold) -> None:
    checkout = tmp_path / "R"
    write_checkout_head(checkout)
    run_id = "ask-20261225T010203-abcdef"
    assert lr.enqueue(root, run_id, {"root": str(checkout), "mode": "product"}, "x")
    if hold == "repo":
        _hold(checkout)
        placed = checkout / ".coordinator-local" / "automatic-recovery.hold"
    else:
        placed = record_dir(checkout, run_id) / "held.json"
        placed.parent.mkdir(parents=True, exist_ok=True)
        placed.write_text("{" if hold == "unreadable" else json.dumps({
            "holder_session": "sess-9", "pm_turn_ref": "turn-4", "release_condition": "PM says go", "held_at": "2026-12-25T00:00:00Z",
        }), encoding="utf-8")
    assert lr.next_due(root, time.time()) is None
    assert (lr.queue_dir(root) / f"{run_id}.json").exists()
    placed.unlink()
    assert lr.next_due(root, time.time()) is not None
