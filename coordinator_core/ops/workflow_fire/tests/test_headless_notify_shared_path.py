"""Pure unit coverage for headless truth on the existing 70 notification path."""
from concurrent.futures import ThreadPoolExecutor
import os
import threading
from types import SimpleNamespace

import psutil
import pytest

from coordinator_core.agent_pipe import bridge
from coordinator_core.ops.workflow_fire import fire, headless, notify
from pathlib import Path


def record(**extra):
    return {"executor": "headless", "fire_id": "fixture", "state": "exited", "pid": 0,
            "exit_code": 0, "outcome": "clean", "result": {"actual": "returned"},
            "landing": {"sha": "actual-sha"}, "journal_path": "actual-journal",
            "notify_to": "codex-parent", **extra}


@pytest.fixture(autouse=True)
def preserve_headless_semantics(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(fire, "_refresh_record_state", lambda *a: pytest.fail("Claude log classification"))
    monkeypatch.setattr(fire, "_write_record", lambda *a: pytest.fail("Claude annotation on write"))


def test_live_writer_defers_shared_delivery_without_record_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    value = record(pid=os.getpid(), pid_birth=psutil.Process().create_time())
    headless._save(path, value)
    before = path.read_bytes()
    monkeypatch.setattr(bridge, "route", lambda *a: pytest.fail("notified before owner release"))
    assert notify.refresh_record(path, value) == value
    assert path.read_bytes() == before


def test_released_writer_uses_existing_stable_id_and_preserves_landing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    value = record(notify_owner_pid=os.getpid(), notify_owner_released=True)
    headless._save(path, value)
    delivered = []
    monkeypatch.setattr(bridge, "route", lambda msg: delivered.append(msg) or SimpleNamespace(status="queued"))
    result = notify.refresh_record(path, value)
    assert result["notified_at"] and result["result"] == value["result"] and result["landing"] == value["landing"]
    assert "actual-sha" in delivered[0].content and "actual-journal" in delivered[0].content
    assert "driver-done" not in delivered[0].content
    notify.refresh_record(path, result)
    notify.refresh_record(path, fire._read_record(path))
    assert len(delivered) == 1


def test_unchanged_delivered_outcome_stays_silent_without_notified_at_and_changed_outcome_sends(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    value = record(notify_owner_released=True, exit_code=None, outcome="unknown", landing=None)
    headless._save(path, value)
    delivered = []
    monkeypatch.setattr(bridge, "route", lambda msg: delivered.append(msg) or SimpleNamespace(status="queued"))
    first = notify.refresh_record(path, value)
    assert first["notified_at"] and len(delivered) == 1
    headless._save(path, {k: v for k, v in first.items() if k not in ("notified_at", "notify_status")})
    again = notify.refresh_record(path, fire._read_record(path))
    assert again["notified_at"] and len(delivered) == 1
    headless._save(path, {**again, "exit_code": 0, "outcome": "clean", "landing": {"sha": "s"}})
    changed = notify.refresh_record(path, fire._read_record(path))
    assert len(delivered) == 2 and delivered[1].id != delivered[0].id and changed["notified_at"]


def test_changed_outcome_refused_clears_notified_at_so_it_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    value = record(notify_owner_released=True)
    headless._save(path, value)
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="queued"))
    first = notify.refresh_record(path, value)
    changed = {**first, "landing": {"sha": "other"}}
    headless._save(path, changed)
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="refused", reason="paused"))
    held = notify.refresh_record(path, changed)
    assert "notified_at" not in held and "paused" in held["notify_error"]


def test_post_owner_read_keeps_final_checkpoint_written_during_death_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    stale = record(state="running", pid=123)
    final = record(notified_at="accepted", notify_status="queued", landing={"sha": "final-sha"})
    headless._save(path, stale)
    def completed(pid):
        headless._save(path, final)
        raise psutil.NoSuchProcess(pid)
    monkeypatch.setattr(psutil, "Process", completed)
    monkeypatch.setattr(bridge, "route", lambda *a: pytest.fail("replayed completed writer"))
    monkeypatch.setattr(headless, "_refresh_owner_workflow", lambda *a: pytest.fail("replayed the driver's title"))
    assert notify.refresh_record(path, stale) == final
    assert fire._read_record(path) == final


def test_dead_before_terminal_write_reports_incomplete_without_claude_envelope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.locked_write import held_lock

    path = tmp_path / "fire.json"
    value = record(state="running")
    headless._save(path, value)
    delivered, titles = [], []

    def refresh(checkpoint):
        with held_lock(path.resolve(), timeout=0):
            assert fire._read_record(path)["state"] == "exited"
        titles.append(checkpoint)

    monkeypatch.setattr(headless, "_refresh_owner_workflow", refresh)
    monkeypatch.setattr(bridge, "route", lambda msg: delivered.append(msg) or SimpleNamespace(status="queued"))
    result = notify.refresh_record(path, value)
    assert result["outcome"] == "failed" and result["exit_code"] is None
    assert result["exit_code_unrecoverable"] and result["stderr_tail"]
    assert result["result"] == value["result"] and result["landing"] == value["landing"]
    assert "Workflow incomplete" in delivered[0].content and "driver-done" not in delivered[0].content
    notify.refresh_record(path, value)
    assert len(titles) == 1 and titles[0]["outcome"] == "failed"


def test_delivery_checkpoint_failure_preserves_durable_exit_and_title(tmp_path, monkeypatch):
    path = tmp_path / "fire.json"
    original = record(state="running")
    headless._save(path, original)
    save_record = headless._save_record
    titles = []

    def save(target, checkpoint):
        if checkpoint.get("notified_at"):
            raise OSError("fixture: delivery checkpoint failed")
        save_record(target, checkpoint)

    monkeypatch.setattr(headless, "_save_record", save)
    monkeypatch.setattr(headless, "_refresh_owner_workflow", titles.append)
    monkeypatch.setattr(notify, "notify_terminal", lambda value: {**value, "notified_at": "fixture-delivered"})

    result = notify.refresh_record(path, original)

    assert result["state"] == "exited" and "delivery checkpoint failed" in result["notify_error"]
    assert titles == [fire._read_record(path)]
    assert "notified_at" not in titles[0]


VALIDATION = {"em_duty": "Confirm from the evidence that the stated task succeeded; the run ending does not establish it.",
              "stated_task": "ship the widget", "exit_criterion": "widget test passes [unaccepted]",
              "ran": ["leg a: ran"], "not_checked": ["leg b: queued"]}


def _delivered_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra) -> str:
    path = tmp_path / "fire.json"
    value = record(notify_owner_released=True, **extra)
    headless._save(path, value)
    delivered = []
    monkeypatch.setattr(bridge, "route", lambda msg: delivered.append(msg) or SimpleNamespace(status="queued"))
    notify.refresh_record(path, value)
    assert len(delivered) == 1
    return delivered[0].content


@pytest.mark.parametrize("extra, label", [
    ({}, "Workflow completed"),
    ({"exit_code": 1, "outcome": "failed"}, "Workflow failed"),
    ({"exit_code": None, "outcome": "unknown", "landing": None}, "Workflow incomplete"),
])
def test_result_validation_ends_the_notice_for_clean_failed_and_incomplete(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict, label: str) -> None:
    text = _delivered_text(tmp_path, monkeypatch, result={"validation": VALIDATION}, **extra)
    assert label in text
    last = text.splitlines()[-1]
    assert last.startswith("Validation: Confirm from the evidence that the stated task succeeded")
    assert "Task: ship the widget" in last and "widget test passes [unaccepted]" in last
    assert "Ran: leg a: ran" in last and "Not checked: leg b: queued" in last


def test_landing_close_validation_is_read_when_the_result_holds_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = _delivered_text(tmp_path, monkeypatch, landing={"sha": "s", "close": {"validation": VALIDATION}})
    assert "Task: ship the widget" in text.splitlines()[-1]


@pytest.mark.parametrize("extra", [
    {},
    {"result": {"validation": "garbage"}, "landing": {"close": {"validation": ["x"]}}},
    {"result": {"validation": {"ran": 5, "not_checked": {"a": 1}, "stated_task": 7}}},
])
def test_missing_or_malformed_validation_reads_not_held_and_still_delivers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict) -> None:
    text = _delivered_text(tmp_path, monkeypatch, **extra)
    last = text.splitlines()[-1]
    assert last.startswith("Validation: ") and "Confirm from the evidence" in last
    assert "Ran: not held" in last and "Not checked: not held" in last
    assert "Workflow completed" in text


def test_preflight_failure_keeps_its_text_without_a_validation_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = _delivered_text(tmp_path, monkeypatch, outcome="failed", exit_code=1, error="boom",
                           outcome_basis="headless preflight failed before execution")
    assert text == "Workflow failed before execution: fire_id=fixture error=boom"


def test_outcome_delivered_before_the_block_existed_is_not_resent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    value = record(notify_owner_released=True, notified_at="earlier", notify_status="queued")
    headless._save(path, value)
    from coordinator_core.agent_pipe import notice_ledger
    old = notify._text(value, validation=False)
    notice_ledger._set(notice_ledger._path("fixture", notify.FROM_IDENTITY, "codex-parent"), {},
                       notice_ledger._sha(old), notice_ledger.DELIVERED, "m1")
    monkeypatch.setattr(bridge, "route", lambda *a: pytest.fail("resent a delivered outcome for the added block"))
    assert notify.refresh_record(path, value) == value


def test_shared_kernel_claim_serializes_owner_and_recovery_actors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fire.json"
    value = record(notify_owner_released=True)
    headless._save(path, value)
    entered, release = threading.Event(), threading.Event()
    deliveries = []
    def deliver(message) -> SimpleNamespace:
        deliveries.append(message)
        entered.set()
        assert release.wait(2)
        return SimpleNamespace(status="queued")
    monkeypatch.setattr(bridge, "route", deliver)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(notify.refresh_record, path, value)
        try:
            assert entered.wait(2)
            assert not notify.refresh_record(path, value).get("notified_at")
            assert len(deliveries) == 1
        finally:
            release.set()
        assert first.result(timeout=2)["notified_at"]


def test_pid_reuse_rejects_old_birth_and_unreadable_identity_defers(monkeypatch: pytest.MonkeyPatch) -> None:
    process = SimpleNamespace(create_time=lambda: 20, is_running=lambda: True, status=lambda: "running")
    monkeypatch.setattr(psutil, "Process", lambda pid: process)
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: 20)
    assert not notify._headless_owner_live(record(pid=123, pid_birth=10))
    assert notify._headless_owner_live(record(pid=123, pid_birth=20))
    def denied(pid):
        raise psutil.AccessDenied(pid)
    monkeypatch.setattr(psutil, "Process", denied)
    assert notify._headless_owner_live(record(pid=123))


def test_unaddressed_headless_history_avoids_legacy_fastpath_classification(tmp_path: Path) -> None:
    path = tmp_path / "fire.json"
    value = record(notify_to=None)
    headless._save(path, value)
    assert notify.refresh_record(path, value) == value


def test_oversized_landing_dict_projects_to_bounded_summary() -> None:
    import json

    bloated = {
        "committed": True,
        "sha": "0123456789abcdef0123456789abcdef01234567",
        "run_id": "ask-1",
        "close": {"files": [f"pkg/file_{i}.py" for i in range(100)], "notes": "x" * 2000},
    }
    view = notify._landing_view(record(landing=bloated))
    assert view == {"committed": True, "sha": bloated["sha"], "run_id": "ask-1"}
    assert len(json.dumps(view)) <= notify._LANDING_BRIEF_CAP_BYTES
