"""Tests for ``dispatch.run_terminality``: every classification row, path refusals, zero spawns."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
from coordinator_core.ops.dispatch_emit import run_terminality as op
from coordinator_core.ops.workflow_fire import fire, session_runs

RUN = "warp-demo-20261101T000000-abc123"
FIRE = "e" * 32
HALTED_REASON = "halted run; refire starts a new run"


def _cpu() -> float:
    """Process time including reaped children; `time.process_time` omits them."""
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system


@pytest.fixture
def record(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    rec = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    rec.mkdir(parents=True)
    return rec


def _halt(record, **extra) -> None:
    halted_run._write(record, {"status": halted_run.STATUS_HALTED, "halted": RUN, "sizing_rel": None, **extra})


@pytest.fixture(autouse=True)
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    registry = tmp_path / "fire-registry"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    session_runs._FIRE_INDEX.clear()
    return registry


@pytest.fixture
def child():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _fire(registry: Path, pid: int, state: str = "running") -> None:
    record = {"fire_id": FIRE, "pid": pid, "pid_birth": fire._pid_birth(pid), "state": state,
              "run_id": RUN, "started_at": 1_000_000.0}
    fire._write_record(fire._record_path(registry, FIRE), record)


def _call(root, run_dir=None):
    return op._handler({"run_dir": run_dir or f"{ask_contract.RECORD_DIR_ROOT}/{RUN}"}, root)


def _expect(reply, terminal, resumable, reason) -> None:
    assert reply == {"ok": True, "run_id": RUN, "terminal": terminal, "resumable": resumable, "reason": reason}


def _expect_unknown_liveness(reply, resumable=False) -> None:
    assert reply["ok"] is True and reply["terminal"] is True and reply["resumable"] is resumable
    assert reply["reason"].startswith(HALTED_REASON) and "driver liveness unknown" in reply["reason"]


@pytest.fixture
def receipt_checkouts(tmp_path):
    primary = tmp_path / "primary"
    common = primary / ".git"
    linked = tmp_path / "linked"
    private = common / "worktrees" / "linked"
    private.mkdir(parents=True)
    linked.mkdir()
    (linked / ".git").write_text("gitdir: ../primary/.git/worktrees/linked\n", encoding="utf-8")
    (private / "commondir").write_text("../..\n", encoding="utf-8")
    for root, status in ((common, "resumed"), (primary, "closed"), (linked, "landed")):
        run = root / ask_contract.RECORD_DIR_ROOT / RUN
        run.mkdir(parents=True)
        halted_run._write(run, {"status": status, "halted": RUN})
    return common, primary, linked


@pytest.fixture
def warm_receipt_request(monkeypatch):
    from coordinator_core.warm import dispatch_ack, server

    monkeypatch.setattr(server, "_ack_store", dispatch_ack.AckStore(boot_ns=0))
    token = "receipt-test-token"
    version = SimpleNamespace(is_skewed=lambda presented: presented != token)

    def dispatch(frame, *, caller):
        return server._pool_dispatch_worker_body(frame, caller)

    def request(cwd, method, params, *, authenticated=True):
        frame = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "invoke.from_argv",
            "params": {"cwd": str(cwd), "argv": [method, json.dumps(params)]},
        }
        if authenticated:
            frame["_engine_token"] = token
        replies = []
        server._serve_line(
            (json.dumps(frame) + "\n").encode(),
            write=replies.append,
            version_state=version,
            server_sha=None,
            close_listener=lambda: None,
            drain=lambda: None,
            release_in_flight=lambda: None,
            dispatch=dispatch,
        )
        [reply] = replies
        return json.loads(reply)

    return request


def test_warm_terminality_uses_request_checkout(receipt_checkouts, warm_receipt_request):
    from coordinator_core.ipc import resolve_op_repo_key
    from coordinator_core.warm.server import UNTRUSTED_CALLER_ERROR

    common, primary, linked = receipt_checkouts
    for neighbor in ("dispatch.research_belt_gate", "dispatch.docs_check_rag_gate"):
        assert resolve_op_repo_key(neighbor, linked.resolve()) == common.resolve()
    run_dir = f"{ask_contract.RECORD_DIR_ROOT}/{RUN}"
    params = {"run_dir": run_dir}
    refused = warm_receipt_request(linked, op.OP_NAME, params, authenticated=False)
    assert refused["error"]["code"] == UNTRUSTED_CALLER_ERROR

    invalid = {"run_dir": "../outside"}
    result = warm_receipt_request(linked, op.OP_NAME, invalid)["result"]
    assert result["exit_code"] == 1
    assert json.loads(result["stdout"])["result"] == op._handler(invalid, linked)

    for root, path, reason in (
        (linked, run_dir, "halt marker landed"),
        (primary, run_dir.replace("/", "\\"), "halt marker closed"),
    ):
        result = warm_receipt_request(root, op.OP_NAME, {"run_dir": path})["result"]
        assert result["exit_code"] == 0, result
        _expect(json.loads(result["stdout"])["result"], True, False, reason)


def test_halted_run_is_terminal_and_not_resumable(tmp_path: Path, record) -> None:
    _halt(record)
    _expect_unknown_liveness(_call(tmp_path))


def test_literal_abandoned_halt_is_terminal_and_the_read_only_classifier_skips_the_stage_stamp(
    tmp_path: Path, record, monkeypatch
) -> None:
    _halt(record, halted="abandoned")
    _expect_unknown_liveness(_call(tmp_path))
    monkeypatch.setattr(halted_run, "reconcile_terminal_fire_stage", lambda *a, **k: pytest.fail("wrote"))
    marker = {"status": "halted", "halted": "abandoned"}
    reply = op.classify_marker(tmp_path, "r1", marker, reconcile=False)
    assert reply["terminal"] is True and reply["resumable"] is False


def test_usage_limit_halt_is_terminal_and_resumable(tmp_path: Path, record) -> None:
    _halt(record, halted="usage_limit")
    _expect_unknown_liveness(_call(tmp_path), resumable=True)


def test_halt_then_mark_landed_is_terminal(tmp_path: Path, record) -> None:
    _halt(record)
    assert halted_run.mark_landed(record, "a" * 40)
    _expect(_call(tmp_path), True, False, "halt marker landed")


@pytest.mark.parametrize("status", ["superseded", "closed"])
def test_superseded_and_closed_are_terminal(tmp_path: Path, record, status) -> None:
    halted_run._write(record, {"status": status, "halted": RUN})
    _expect(_call(tmp_path), True, False, f"halt marker {status}")


def test_released_halt_is_terminal_and_resumable_only_on_usage_limit(tmp_path: Path, record) -> None:
    _halt(record)
    assert halted_run.record_released(record, "b" * 40, "shipped elsewhere")
    _expect(_call(tmp_path), True, False, "halt released; refire starts a new run")


def test_resumed_is_neither(tmp_path: Path, record) -> None:
    _halt(record)
    assert halted_run.mark_resumed(record)
    _expect(_call(tmp_path), False, False, "resumed by a successor run")


def _stage(record, **fields) -> None:
    (record / "run-stage.json").write_text(json.dumps(fields), encoding="utf-8")


def test_wedged_resumed_marker_is_resumable_and_names_resume_paused(tmp_path: Path, record) -> None:
    _halt(record)
    assert halted_run.mark_resumed(record)
    _stage(record, stage="halted")
    before = sorted(p.name for p in record.iterdir())
    _expect(_call(tmp_path), False, True, "resumed with no live fire; recover via dispatch.resume_paused")
    assert sorted(p.name for p in record.iterdir()) == before


def test_resumed_with_a_live_fire_or_a_fire_id_stays_resumed_by_a_successor(
    tmp_path: Path, record, monkeypatch: pytest.MonkeyPatch
) -> None:
    _halt(record)
    assert halted_run.mark_resumed(record)
    _stage(record, stage="executing", fire_id=FIRE)
    _expect(_call(tmp_path), False, False, "resumed by a successor run")
    _stage(record, stage="halted")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    _expect(_call(tmp_path), False, False, "resumed by a successor run")


def test_stall_cleared_check_stays_first_on_a_wedged_marker(tmp_path: Path, record) -> None:
    _halt(record)
    assert halted_run.mark_resumed(record)
    _stage(record, stage="halted")
    marker = json.loads((record / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    halted_run._write(record, {**marker, halted_run.STALL_CLEARED_FIELD: True})
    _expect(_call(tmp_path), False, False, "staged stall cleared; the run is live")


def test_unknown_status_keeps_the_dir(tmp_path: Path, record) -> None:
    halted_run._write(record, {"status": "weird"})
    _expect(_call(tmp_path), False, False, "unrecognised halt marker status")


@pytest.mark.parametrize("body", ["{not json", "[1, 2]"])
def test_corrupt_marker_is_neither(tmp_path: Path, record, body) -> None:
    (record / halted_run.HALTED_FILE).write_text(body, encoding="utf-8")
    _expect(_call(tmp_path), False, False, "unreadable halt marker")


def _outcome(record, outcome) -> None:
    (record / ask_contract.RUN_OUTCOME_FILE).write_text(
        json.dumps({"inline_review": {}, "objective_loop": {"outcome": outcome}}), encoding="utf-8"
    )


@pytest.mark.parametrize("outcome", ["impossible", "doctrine_conflict"])
def test_terminal_run_outcome_without_marker_is_terminal(tmp_path: Path, record, outcome) -> None:
    _outcome(record, outcome)
    _expect(_call(tmp_path), True, False, f"run outcome {outcome}")


def test_non_terminal_run_outcome_fails_closed(tmp_path: Path, record) -> None:
    _outcome(record, "exhausted")
    _expect(_call(tmp_path), False, False, "no halt marker or terminal outcome")


def test_marker_wins_over_run_outcome(tmp_path: Path, record) -> None:
    _outcome(record, "impossible")
    _halt(record)
    _expect_unknown_liveness(_call(tmp_path))


def test_empty_dir_is_neither(tmp_path: Path, record) -> None:
    _expect(_call(tmp_path), False, False, "no halt marker or terminal outcome")


def test_backslash_path_resolves(tmp_path: Path, record) -> None:
    _halt(record)
    _expect_unknown_liveness(_call(tmp_path, f"{ask_contract.RECORD_DIR_ROOT}\\{RUN}".replace("/", "\\")))


@pytest.mark.parametrize("bad", [
    "state/warp/../../etc", "state", "state/warp", "state/warp/a/b", "../outside", "other/dir",
    "state/warp/missing-run", "", "/abs/state/warp/x",
])
def test_paths_outside_record_root_or_missing_refuse_and_write_nothing(tmp_path: Path, record, bad) -> None:
    _halt(record)
    (tmp_path / "other" / "dir").mkdir(parents=True)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    reply = _call(tmp_path, bad) if bad else op._handler({"run_dir": bad}, tmp_path)
    assert reply["ok"] is False and reply["error"]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before


def test_file_instead_of_dir_and_missing_param_refuse(tmp_path: Path, record) -> None:
    (record.parent / "afile").write_text("x", encoding="utf-8")
    assert _call(tmp_path, f"{ask_contract.RECORD_DIR_ROOT}/afile")["ok"] is False
    assert op._handler({}, tmp_path)["ok"] is False
    assert op._handler({"run_dir": RUN}, None)["ok"] is False


def test_halt_with_live_fire_driver_is_pending_then_terminal_after_exit(tmp_path: Path, record, registry, child) -> None:
    _halt(record, fire_id=FIRE)
    _fire(registry, child.pid)
    _expect(_call(tmp_path), False, False, f"halt pending: fire {FIRE} driver still live; terminal when it exits")
    child.kill()
    child.wait()
    _expect(_call(tmp_path), True, False, HALTED_REASON)


def test_live_driver_resolved_by_registry_scan_is_pending(tmp_path: Path, record, registry, child) -> None:
    _halt(record)
    _fire(registry, child.pid)
    _expect(_call(tmp_path), False, False, f"halt pending: fire {FIRE} driver still live; terminal when it exits")


def test_halt_with_exited_fire_is_terminal_and_usage_limit_stays_resumable(tmp_path: Path, record, registry, child) -> None:
    _halt(record, halted="usage_limit", fire_id=FIRE)
    _fire(registry, child.pid, state="exited")
    _expect(_call(tmp_path), True, True, HALTED_REASON)


def test_unreadable_fire_record_is_terminal_and_says_liveness_unknown(tmp_path: Path, record) -> None:
    _halt(record, fire_id=FIRE)
    reply = _call(tmp_path)
    _expect_unknown_liveness(reply)
    assert FIRE in reply["reason"]


def test_released_halt_skips_the_liveness_probe(tmp_path: Path, record, registry, child) -> None:
    _halt(record, fire_id=FIRE)
    _fire(registry, child.pid)
    assert halted_run.record_released(record, "b" * 40, "shipped elsewhere")
    _expect(_call(tmp_path), True, False, "halt released; refire starts a new run")


def test_zero_spawns_and_under_50ms(tmp_path: Path, record, registry, child, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(record, fire_id=FIRE)
    _fire(registry, child.pid)
    spawned = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, args, *a, **kw) -> None:
            spawned.append(list(args)[:1])
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", _Counting)
    start = _cpu()
    reply = _call(tmp_path)
    elapsed = _cpu() - start
    monkeypatch.undo()
    assert reply["ok"] is True and reply["terminal"] is False and "halt pending" in reply["reason"]
    assert spawned == []
    assert elapsed < 0.05


def test_a_root_with_no_git_entry_is_refused_not_guessed(tmp_path: Path) -> None:
    reply = _call(tmp_path)
    assert reply["ok"] is False and "main_worktree_root" in reply["error"]


def test_a_bare_run_id_resolves_to_its_record_dir(record, tmp_path):
    by_dir = _call(tmp_path)
    by_id = op._handler({"run_id": RUN}, tmp_path)

    assert by_id == by_dir and by_id.get("run_id") == RUN


@pytest.mark.parametrize("bad", ["", "state/warp/x", "..\\x", None])
def test_a_run_id_that_is_not_a_bare_id_is_refused(tmp_path, bad):
    out = op._handler({"run_id": bad}, tmp_path)

    assert out.get("ok") is False
