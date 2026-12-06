"""Tests for ``dispatch.run_terminality``: every classification row, path refusals, zero spawns."""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
from coordinator_core.ops.dispatch_emit import run_terminality as op

RUN = "warp-demo-20261101T000000-abc123"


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


def _call(root, run_dir=None):
    return op._handler({"run_dir": run_dir or f"{ask_contract.RECORD_DIR_ROOT}/{RUN}"}, root)


def _expect(reply, terminal, resumable, reason) -> None:
    assert reply == {"ok": True, "run_id": RUN, "terminal": terminal, "resumable": resumable, "reason": reason}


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
    _expect(_call(tmp_path), True, False, "halted run; refire starts a new run")


def test_usage_limit_halt_is_terminal_and_resumable(tmp_path: Path, record) -> None:
    _halt(record, halted="usage_limit")
    _expect(_call(tmp_path), True, True, "halted run; refire starts a new run")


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
    _expect(_call(tmp_path), True, False, "halted run; refire starts a new run")


def test_empty_dir_is_neither(tmp_path: Path, record) -> None:
    _expect(_call(tmp_path), False, False, "no halt marker or terminal outcome")


def test_backslash_path_resolves(tmp_path: Path, record) -> None:
    _halt(record)
    _expect(_call(tmp_path, f"{ask_contract.RECORD_DIR_ROOT}\\{RUN}".replace("/", "\\")), True, False, "halted run; refire starts a new run")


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


def test_zero_spawns_and_under_50ms(tmp_path: Path, record, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(record)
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
    assert reply["ok"] is True and reply["terminal"] is True
    assert spawned == []
    assert elapsed < 0.05


def test_a_root_with_no_git_entry_is_refused_not_guessed(tmp_path: Path) -> None:
    reply = _call(tmp_path)
    assert reply["ok"] is False and "main_worktree_root" in reply["error"]
