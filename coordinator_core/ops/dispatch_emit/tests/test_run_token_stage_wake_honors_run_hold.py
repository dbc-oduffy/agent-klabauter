"""run_token stage-wait escrow wake: a held run's `refire` waiter spools nothing, keeps its token, and refires once after the clear."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import blocker_check, run_hold, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = pytest.mark.complete

SCRIPT = "scratch/warp/x.mjs"
SIZING = "state/sizings/x.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def spooled(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ask_spool import record as spool

    calls: list = []
    monkeypatch.setattr(spool, "spool_ask", lambda *a, **k: calls.append(k.get("reason")))
    return calls


def _hold(root: Path, run_id: str) -> None:
    run_hold.write_hold(
        record_dir(root, run_id),
        run_hold.HeldRun(holder_session="sess-9", pm_turn_ref="turn-4", release_condition="PM says go", held_at="2026-12-09T00:00:00Z"),
    )


def _waiting(repo: Path) -> None:
    run_token.mint(repo, "waiter", SCRIPT)
    stage_wait.park(repo, "waiter", ["gone"], [], session_id="s1", sizing_rel=SIZING)


def test_the_sweep_wake_of_a_held_run_spools_nothing_and_refires_once_after_the_clear(repo, spooled, monkeypatch) -> None:
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, b: blocker_check.Verdict(blocker_check.CLEARED, {}))
    _waiting(repo)
    _hold(repo, "waiter")

    run_token.sweep_terminal_waiters(repo)

    assert spooled == []
    assert run_token._read_rec(repo, "waiter") is not None
    record = stage_wait.read(repo, "waiter")
    assert record["started"] is False and "resumed_by" not in record

    run_hold.clear_hold(record_dir(repo, "waiter"))
    run_token.sweep_terminal_waiters(repo)
    run_token.sweep_terminal_waiters(repo)

    assert spooled == ["stage-wait: blocker ended"]
    assert stage_wait.read(repo, "waiter")["resumed_by"] == "engine"


def test_the_end_of_a_blocker_run_wakes_a_held_waiter_without_spooling(repo, spooled) -> None:
    run_token.mint(repo, "blocker", SCRIPT)
    run_token.mint(repo, "waiter", SCRIPT)
    stage_wait.park(repo, "waiter", ["blocker"], [], session_id="s1", sizing_rel=SIZING)
    _hold(repo, "waiter")

    run_token.discard(repo, "blocker")

    assert spooled == []
    assert run_token._read_rec(repo, "waiter") is not None
    assert stage_wait.read(repo, "waiter")["started"] is False


@pytest.mark.parametrize("how", ["malformed-json", "directory", "invalid-utf8"])
def test_an_unreadable_hold_wakes_nothing_and_the_sweep_refires_once_when_it_reads_absent(repo, spooled, monkeypatch, how) -> None:
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, b: blocker_check.Verdict(blocker_check.CLEARED, {}))
    _waiting(repo)
    path = record_dir(repo, "waiter") / run_hold.HELD_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    if how == "malformed-json":
        path.write_text("{not json", encoding="utf-8")
    elif how == "directory":
        path.mkdir()
    else:
        path.write_bytes(b'{"holder_session": "\xff\xfe"}')

    run_token.sweep_terminal_waiters(repo)

    assert spooled == [] and run_token._read_rec(repo, "waiter") is not None
    assert stage_wait.read(repo, "waiter")["started"] is False

    path.rmdir() if how == "directory" else path.unlink()
    run_token.sweep_terminal_waiters(repo)

    assert spooled == ["stage-wait: blocker ended"]


def _escrowed_waiter(repo: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    notices: list = []
    monkeypatch.setattr(stage_wait, "_notify_started", lambda root, record: notices.append(record["run_id"]))
    run_token.mint(repo, "blocker", SCRIPT)
    token = run_token.mint(repo, "waiter", SCRIPT)
    assert run_token.escrow(repo, "waiter", token)
    stage_wait.park(repo, "waiter", ["blocker"], [], session_id="s1", sizing_rel=SIZING)
    return notices


def test_a_held_escrowed_waiter_gets_no_started_no_notify_no_stamp_then_wakes_once_after_the_clear(repo, spooled, monkeypatch) -> None:
    notices = _escrowed_waiter(repo, monkeypatch)
    _hold(repo, "waiter")

    run_token.discard(repo, "blocker")

    path = stage_wait._path(repo, "waiter")
    assert not path.with_suffix(stage_wait._STARTED_SUFFIX).exists()
    record = stage_wait.read(repo, "waiter")
    assert not record.get("started") and "resumed_by" not in record
    assert notices == [] and spooled == []
    assert run_token.escrowed(repo, "waiter") is not None
    assert run_token._resume_stage_waiter(repo, {"run_id": "waiter", "resume_action": "refire"}) is False
    assert "resumed_by" not in stage_wait.read(repo, "waiter")

    run_hold.clear_hold(record_dir(repo, "waiter"))
    run_token.sweep_terminal_waiters(repo)
    run_token.sweep_terminal_waiters(repo)

    assert notices == ["waiter"]
    assert stage_wait.read(repo, "waiter")["resumed_by"] == "engine"
    assert run_token.escrowed(repo, "waiter") is not None


def test_a_hold_does_not_stop_a_non_refire_waiter_from_starting(repo, spooled, monkeypatch) -> None:
    notices = _escrowed_waiter(repo, monkeypatch)
    record = stage_wait.read(repo, "waiter")
    record["resume_action"] = "notify"
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    _hold(repo, "waiter")

    run_token.discard(repo, "blocker")

    assert notices == ["waiter"]
    assert stage_wait.read(repo, "waiter")["started"] is True


def test_an_unheld_waiter_still_refires_when_its_blocker_ends(repo, spooled) -> None:
    run_token.mint(repo, "blocker", SCRIPT)
    run_token.mint(repo, "waiter", SCRIPT)
    stage_wait.park(repo, "waiter", ["blocker"], [], session_id="s1", sizing_rel=SIZING)

    run_token.discard(repo, "blocker")

    assert spooled == ["stage-wait: blocker ended"]
