"""A minted or staged run is spared by progress attributable to its own family, never by a peer run's workflow
in the same session, through the drain's stall sweep and the staged-stall retract."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit import halted_run, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RECORD_DIR_ROOT,
    read_run_stage,
    record_dir,
    record_driver_session_at,
    stamp_plan_phase_at,
    write_run_stage_at,
)

SESSION = "sess-shared"
DEAD = "warp-2026-11-30-dead-20261130T155616-2822df"
LIVE = "warp-2026-11-30-live-20261130T160302-bbfc0f"
PARENT = "ask-20261130T150000-aaaaaa"
LATE = drain.MINTED_DISPATCH_DEADLINE_SECONDS + 60
NOW = time.time() + LATE
BOUND = staged_stall.STAGED_STALL_BOUND_SECS



@pytest.fixture(autouse=True)
def _no_epochs(monkeypatch: pytest.MonkeyPatch) -> None:
    # trap: fixture `.git` dirs and session journals are born at test time, after the stamped run activity;
    # the epoch gate would skip every run.
    monkeypatch.setattr(staged_stall, "checkout_epoch", lambda repo_root: None)
    monkeypatch.setattr(staged_stall, "session_epoch", lambda stage: None)
    # trap: `NOW` from import time puts a record stamped later in a long test session inside the deadline.
    monkeypatch.setitem(globals(), "NOW", time.time() + LATE)


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.usage import run_locate

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    sessions = tmp_path / "sessions"
    (sessions / SESSION).mkdir(parents=True)
    monkeypatch.setattr(run_locate, "session_dir_for", lambda sid: sessions / sid if (sessions / sid).is_dir() else None)
    return sessions


def _journal(sessions: Path, name: str, events: list, mtime: float, *, sid: str = SESSION) -> None:
    wf = sessions / sid / "subagents" / "workflows" / name
    wf.mkdir(parents=True, exist_ok=True)
    journal = wf / "journal.jsonl"
    journal.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    os.utime(journal, (mtime, mtime))


def _owned(run_id: str) -> list:
    return [{"type": "launched"}, {"type": "result", "result": {"run_id": run_id}}]


def _planned(root: Path, run_id: str, *, resumed_from: str | None = None, stage: str = "minted") -> Path:
    """A run whose plan stage began (`plan_started_at`, no `phase`) and then went silent."""
    rec = root / RECORD_DIR_ROOT / run_id
    rec.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rec, "minted", session_id=SESSION)
    assert stamp_plan_phase_at(rec)
    if stage == "staged":
        write_run_stage_at(rec, "staged")
    if resumed_from:
        (rec / "run.json").write_text(json.dumps({"resumed_from": resumed_from}), encoding="utf-8")
    return rec


def _halted(root: Path, run_id: str) -> bool:
    return (root / RECORD_DIR_ROOT / run_id / "halted.json").exists()


def test_the_dead_run_is_halted_and_the_live_one_spared_in_one_session(tmp_path, _env) -> None:
    _planned(tmp_path, DEAD)
    _planned(tmp_path, LIVE)
    _journal(_env, "wf_live", _owned(LIVE), NOW - 30)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert _halted(tmp_path, DEAD)
    assert not _halted(tmp_path, LIVE)


def test_a_live_run_whose_journal_names_only_its_parent_ask_is_spared(tmp_path, _env) -> None:
    _planned(tmp_path, LIVE, resumed_from=PARENT)
    _journal(_env, "wf_parent", _owned(PARENT), NOW - 30)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert not _halted(tmp_path, LIVE)


def test_a_parent_named_journal_does_not_spare_an_unrelated_run(tmp_path, _env) -> None:
    _planned(tmp_path, DEAD)
    _journal(_env, "wf_parent", _owned(PARENT), NOW - 30)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert _halted(tmp_path, DEAD)


def test_a_live_run_whose_journal_names_no_run_id_yet_is_spared(tmp_path, _env) -> None:
    _planned(tmp_path, LIVE)
    _journal(_env, "wf_anon", [{"type": "launched"}], NOW - 30)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert not _halted(tmp_path, LIVE)


def test_an_anonymous_journal_older_than_the_run_does_not_spare_it(tmp_path, _env) -> None:
    rec = _planned(tmp_path, DEAD)
    started = json.loads((rec / "run-stage.json").read_text(encoding="utf-8"))["plan_started_at"]
    from coordinator_core.ops import warp_run_deliverable as wrd

    began = wrd._stamp_epoch(started)
    _journal(_env, "wf_old", [{"type": "launched"}], began - 60)
    kwargs = staged_stall.liveness_kwargs(tmp_path, DEAD, json.loads((rec / "run-stage.json").read_text(encoding="utf-8")), NOW)
    assert staged_stall.agent_in_flight(SESSION, began - 120, **kwargs) is False
    assert staged_stall.agent_in_flight(SESSION, began - 120, run_id=DEAD) is True


def test_an_id_merely_quoted_in_another_runs_journal_does_not_spare_the_dead_run(tmp_path, _env) -> None:
    _planned(tmp_path, DEAD)
    quoting = [
        {"type": "launched"},
        {"type": "result", "result": {"run_id": LIVE, "design_brief": f"the sweep halted {DEAD} earlier"}},
    ]
    _journal(_env, "wf_peer", quoting, NOW - 30)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert _halted(tmp_path, DEAD)


def test_a_run_with_more_fresher_peer_journals_than_the_cap_is_still_spared(tmp_path, _env) -> None:
    _planned(tmp_path, LIVE)
    _journal(_env, "wf_own", _owned(LIVE), NOW - 100)
    for n in range(staged_stall.MAX_JOURNALS_PER_RUN + 4):
        _journal(_env, f"wf_peer{n:02d}", _owned(f"warp-2026-11-30-peer-20261130T1700{n:02d}-{n:06x}"), NOW - 30 + n)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert not _halted(tmp_path, LIVE)


def test_a_journal_owning_an_ask_and_its_child_spares_either(tmp_path, _env) -> None:
    _planned(tmp_path, LIVE, resumed_from=PARENT)
    _journal(_env, "wf_both", [*_owned(PARENT), *_owned("warp-2026-11-30-x-20261130T180000-cccccc")], NOW - 30)
    drain._sweep_stalled_launcher_children(str(tmp_path), NOW)
    assert not _halted(tmp_path, LIVE)


def _halted_staged(repo: Path, run_id: str) -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rdir, "staged", session_id=SESSION)
    record_driver_session_at(rdir, SESSION)
    halted_run.write_halt_marker(rdir, halted=staged_stall.HALT_STAGED_STALL, sizing_rel=None, reason="idle")
    return rdir


def _retract(repo: Path, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit import staged_stall_retract

    return staged_stall_retract.retract_staged_stall(repo, run_id, now=NOW)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "served"
    (path / ".git").mkdir(parents=True)
    monkeypatch.setattr(staged_stall, "fire_in_flight", lambda root, run_id, cutoff: False)
    monkeypatch.setattr(halted_run, "_index_call", lambda *a, **k: None)
    return path


def test_retract_with_only_a_peer_runs_live_journal_replies_driver_not_live(repo, _env) -> None:
    _halted_staged(repo, DEAD)
    _journal(_env, "wf_peer", _owned(LIVE), NOW - 30)
    assert _retract(repo, DEAD) == {"ok": False, "run_id": DEAD, "reason": "driver-not-live"}


def test_retract_with_the_runs_own_live_journal_lifts_the_halt(repo, _env) -> None:
    rdir = _halted_staged(repo, DEAD)
    _journal(_env, "wf_own", _owned(DEAD), NOW - 30)
    out = _retract(repo, DEAD)
    assert out["ok"] is True and out["retracted"] is True and out["driver_session"] == SESSION
    assert read_run_stage(repo, DEAD)["stage"] == "staged"
    assert json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["status"] == halted_run.STATUS_RESUMED


def test_the_staged_scan_halts_a_run_a_peers_journal_does_not_own(repo, _env, monkeypatch) -> None:
    rdir = record_dir(repo, DEAD)
    rdir.mkdir(parents=True)
    write_run_stage_at(rdir, "staged", session_id=SESSION)
    old = NOW - (BOUND + 300)
    for path in [rdir, *rdir.iterdir()]:
        os.utime(path, (old, old))
    monkeypatch.setattr(staged_stall.live_run_index, "read", lambda root, ms, **kw: {DEAD: frozenset()})
    _journal(_env, "wf_peer", _owned(LIVE), NOW - 30)
    assert [s.run_id for s in staged_stall.scan(repo, NOW)] == [DEAD]
    _journal(_env, "wf_own", _owned(DEAD), NOW - 30)
    assert staged_stall.scan(repo, NOW) == []
