"""Submit records the EM-context body by digest under `state/em-context/` at each digest-stamping site."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import em_context_record
from coordinator_core.ops.sizing_intake_contract import em_context_digest

pytestmark = pytest.mark.complete

BODY = "Approved-plan lineage and local evidence the EM supplied.\nSecond line."


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git" / "objects").mkdir(parents=True)
    (root / ".git" / "refs").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return root


def _submit(root: Path, args: dict, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": args},
        "session_id": "sess-1",
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }
    try:
        mod.evaluate(payload, emit=lambda params, r: release.wait(30) and {})
    finally:
        release.set()
        for worker in threading.enumerate()[1:]:
            worker.join(10)


def _record_file(root: Path) -> Path:
    return root / em_context_record.RECORD_DIR / f"{em_context_digest(BODY)}.md"


def test_call_level_em_context_is_recorded_by_digest(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _submit(root, {"ask": "do the thing", "em_context": BODY}, monkeypatch)
    assert em_context_record.recorded(root, em_context_digest(BODY)) == BODY


def test_item_em_context_is_recorded_by_digest(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _submit(root, {"asks": [{"ask": "do the thing", "em_context": BODY}]}, monkeypatch)
    assert em_context_record.recorded(root, em_context_digest(BODY)) == BODY


def test_no_em_context_writes_no_record(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _submit(root, {"ask": "do the thing"}, monkeypatch)
    assert not (root / em_context_record.RECORD_DIR).exists()


def test_record_write_failure_is_advisory_and_never_refuses(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    def boom(*_a, **_k):
        raise OSError("disk full")

    logged: list[str] = []
    monkeypatch.setattr(em_context_record, "record", boom)
    monkeypatch.setattr(mod, "_log_fail_open", lambda cause, call=None: logged.append(cause))
    mod._record_em_context(root, BODY, em_context_digest(BODY))
    assert logged and "disk full" in logged[0]


def test_digest_mismatch_is_logged(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    logged: list[str] = []
    monkeypatch.setattr(mod, "_log_fail_open", lambda cause, call=None: logged.append(cause))
    mod._record_em_context(root, BODY, "0" * 64)
    assert logged and "!=" in logged[0]
