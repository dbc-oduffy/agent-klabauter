"""warp_live: a run holding a halted or landed marker is never live, even with an unconsumed token."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core import warp_live
from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from pathlib import Path

SIZING = "state/sizings/mine.yaml"
SCRIPT = "scratch/warp/run.workflow.mjs"
RUN = "warp-mine-20261021T191648-bb4d27"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    managed = tmp_path / "managed"
    legacy = tmp_path / "legacy"
    managed.mkdir()
    legacy.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: legacy / name)
    run_token.mint(root, RUN, SCRIPT, session_id="s1", sizing_rel=SIZING)
    warp_live.record_submission(
        root, RUN, session_id="s1", transcript_path=None, script_path=SCRIPT, sizing_rel=SIZING
    )
    return root


def _live(root):
    return (
        warp_live.live_run_for_sizing(root, SIZING, session_id="s1"),
        warp_live.live_run_for_session(root, "s1"),
    )


def _mark(root, status) -> None:
    d = root / "state" / "warp" / RUN
    d.mkdir(parents=True, exist_ok=True)
    (d / halted_run.HALTED_FILE).write_text(json.dumps({"status": status}), encoding="utf-8")


def test_unmarked_run_with_live_token_reads_live(repo) -> None:
    assert _live(repo) == (RUN, RUN)


@pytest.mark.parametrize("status", ["halted", "landed"])
def test_halted_or_landed_marker_overrides_a_stale_live_token(repo, status) -> None:
    _mark(repo, status)
    assert run_token.is_live(repo, RUN)
    assert _live(repo) == (None, None)


def _age_marker(root, offset: float) -> None:
    sub = warp_live._submission_path(root, RUN).stat().st_mtime
    marker = root / "state" / "warp" / RUN / halted_run.HALTED_FILE
    os.utime(marker, (sub + offset, sub + offset))


def test_resumed_marker_with_a_newer_submission_reads_live(repo) -> None:
    _mark(repo, "resumed")
    _age_marker(repo, -10)
    assert warp_live.run_has_no_runner(repo, RUN) is False
    assert _live(repo) == (RUN, RUN)


def test_resumed_marker_with_no_fire_and_no_newer_submission_is_not_live(repo) -> None:
    _mark(repo, "resumed")
    _age_marker(repo, 10)
    assert warp_live.run_has_no_runner(repo, RUN) is True
    assert _live(repo) == (None, None)


def test_resumed_marker_with_a_live_fire_reads_live(repo, monkeypatch) -> None:
    _mark(repo, "resumed")
    _age_marker(repo, 10)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda _r, _id: True)
    assert warp_live.run_has_no_runner(repo, RUN) is False
    assert _live(repo) == (RUN, RUN)


def test_resumed_marker_past_minted_stage_reads_live(repo) -> None:
    _mark(repo, "resumed")
    _age_marker(repo, 10)
    (repo / "state" / "warp" / RUN / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    assert warp_live.run_has_no_runner(repo, RUN) is False
    assert _live(repo) == (RUN, RUN)


@pytest.mark.parametrize("cause", ["minted_without_dispatch", "abandoned_at_minted"])
def test_halted_no_fire_cause_has_no_runner_but_a_fire_overrides(repo, monkeypatch, cause) -> None:
    d = repo / "state" / "warp" / RUN
    d.mkdir(parents=True, exist_ok=True)
    (d / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": cause}), encoding="utf-8")
    assert warp_live.run_has_no_runner(repo, RUN) is True
    assert _live(repo) == (None, None)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda _r, _id: True)
    assert warp_live.run_has_no_runner(repo, RUN) is False


def test_halted_with_an_ordinary_cause_is_not_a_no_runner_run(repo) -> None:
    d = repo / "state" / "warp" / RUN
    d.mkdir(parents=True, exist_ok=True)
    (d / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": "stalled"}), encoding="utf-8")
    assert warp_live.run_has_no_runner(repo, RUN) is False


def test_halted_agrees_with_revise_run_live(repo) -> None:
    _mark(repo, "halted")
    d = record_dir(repo, RUN)
    halted_run.mark_revised(d, "2026-10-21T19:30:00Z")
    revise_live = run_token.is_live(repo, RUN) and halted_run.revised_halt(d) is None
    assert revise_live is False
    assert _live(repo) == (None, None)


def _halt(root, cause) -> None:
    d = root / "state" / "warp" / RUN
    d.mkdir(parents=True, exist_ok=True)
    (d / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": cause}), encoding="utf-8")


def test_the_marker_is_read_once_within_a_call(repo, monkeypatch) -> None:
    _halt(repo, "minted_without_dispatch")
    real, reads = warp_live._read_json, []
    monkeypatch.setattr(warp_live, "_read_json", lambda p: reads.append(p.name) or real(p))
    with call_io_scope.call_io_scope():
        assert [warp_live.run_has_no_runner(repo, RUN) for _ in range(5)] == [True] * 5
        assert reads.count(halted_run.HALTED_FILE) == 1
    with call_io_scope.call_io_scope():
        warp_live.run_has_no_runner(repo, RUN)
    assert reads.count(halted_run.HALTED_FILE) == 2


def test_a_runner_gained_within_the_call_is_seen(repo, monkeypatch) -> None:
    _halt(repo, "minted_without_dispatch")
    with call_io_scope.call_io_scope():
        assert warp_live.run_has_no_runner(repo, RUN) is True
        monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda _r, _id: True)
        assert warp_live.run_has_no_runner(repo, RUN) is False


def test_a_submission_made_within_the_call_is_seen(repo) -> None:
    _mark(repo, "resumed")
    _age_marker(repo, 10)
    with call_io_scope.call_io_scope():
        assert warp_live.run_has_no_runner(repo, RUN) is True
        marker = repo / "state" / "warp" / RUN / halted_run.HALTED_FILE
        later = marker.stat().st_mtime + 5
        os.utime(warp_live._submission_path(repo, RUN), (later, later))
        assert warp_live.run_has_no_runner(repo, RUN) is False


def test_a_marker_changed_within_the_call_is_read_again(repo) -> None:
    _halt(repo, "minted_without_dispatch")
    with call_io_scope.call_io_scope():
        assert warp_live.run_has_no_runner(repo, RUN) is True
        _halt(repo, "stalled")
        assert warp_live.run_has_no_runner(repo, RUN) is False
        (repo / "state" / "warp" / RUN / halted_run.HALTED_FILE).unlink()
        assert warp_live.run_has_no_runner(repo, RUN) is False
        _halt(repo, "minted_without_dispatch")
        assert warp_live.run_has_no_runner(repo, RUN) is True
