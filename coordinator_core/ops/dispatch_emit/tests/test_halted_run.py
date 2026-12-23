"""halted_run: marker round-trip, newest-dir rule, and the refusals that yield None."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import halt_pauses
from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from os import _ScandirIterator

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-10-16-foo.yaml"
STEM = "2026-10-16-foo"


def _dir(root, stamp):
    return root / RECORD_DIR_ROOT / f"warp-{STEM}-{stamp}"


NO_LEG_STAMP = {"measured_at": None, "head_sha": None, "current_head": None, "stale": True}


def test_round_trip(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    p = hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert p == d / hr.HALTED_FILE
    written = json.loads(p.read_text())
    written.pop(hr.HALT_ENGINE_FIELD, None)
    assert written.pop(hr.HALT_WRITER_FIELD)
    assert written.pop(hr.HALTED_AT_FIELD)
    refire = written.pop("next_action")
    assert refire["kind"] == "refire" and "dispatch.resume_paused" not in written["resume_command"]
    assert written == {
        "status": "halted", "halted": "criterion_not_met", "sizing_rel": SIZING, "test_leg": NO_LEG_STAMP,
        "resume_command": halt_pauses.recovery_command_for(tmp_path, d.name, SIZING, halted="criterion_not_met"),
        "reason": hr.halt_reason_for("criterion_not_met"),
    }
    assert hr.halted_run_for(tmp_path, SIZING) == d.name
    assert hr.mark_resumed(d) is True
    assert json.loads(p.read_text())["status"] == hr.STATUS_RESUMED
    assert json.loads(p.read_text())["halted"] == "criterion_not_met"
    assert hr.halted_run_for(tmp_path, SIZING) is None
    assert hr.mark_resumed(d) is False


def _indexed_halted_run(root, stamp):
    """A halted run whose marker predates its index entry, so `fresh_entry` answers from the entry."""
    d = _dir(root, stamp)
    marker = hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    old = time.time() - 10
    os.utime(marker, (old, old))
    idx.rebuild(root)
    idx.add_run(root, d.name, ["a.py"], at_ns=time.time_ns() - 1_000_000_000)
    return d


def test_fresh_entry_memo_never_serves_the_state_before_record_released(tmp_path: Path) -> None:
    d = _indexed_halted_run(tmp_path, "20261016T010000-aaaaaa")
    with call_io_scope.call_io_scope():
        assert idx.fresh_entry(tmp_path, d.name) is not None
        assert idx.fresh_entry(tmp_path, d.name) is not None
        assert hr.record_released(d, "b" * 40, "landed") is True
        assert idx.fresh_entry(tmp_path, d.name) is None


def test_fresh_entry_memo_never_serves_the_state_before_mark_landed(tmp_path: Path) -> None:
    d = _indexed_halted_run(tmp_path, "20261016T020000-bbbbbb")
    with call_io_scope.call_io_scope():
        assert idx.fresh_entry(tmp_path, d.name) is not None
        assert hr.mark_landed(d, "c" * 40) is True
        assert idx.fresh_entry(tmp_path, d.name) is None


def test_mark_superseded_writes_dispositions_only_when_given(tmp_path: Path) -> None:
    a = _dir(tmp_path, "20261016T010000-aaaaaa")
    b = _dir(tmp_path, "20261016T020000-bbbbbb")
    for d in (a, b):
        hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    disp = {"a.py": hr.DISPOSITION_LANDED, "b.py": hr.DISPOSITION_SUPERSEDED, "scratch/c.log": hr.DISPOSITION_SCRATCH}
    assert hr.mark_superseded(a, hr._read(a), {"e": 1}, dispositions=disp) is True
    data = json.loads((a / hr.HALTED_FILE).read_text())
    assert data["status"] == hr.STATUS_SUPERSEDED and data[hr.PATH_DISPOSITIONS_FIELD] == disp
    assert hr.mark_superseded(b, hr._read(b), {"e": 1}) is True
    data = json.loads((b / hr.HALTED_FILE).read_text())
    assert data["status"] == hr.STATUS_SUPERSEDED and hr.PATH_DISPOSITIONS_FIELD not in data
    assert hr.mark_superseded(a, hr._read(a), {"e": 1}, dispositions=disp) is False


ENGINE_A = "a" * 40
ENGINE_B = "b" * 40


def _engine(monkeypatch: pytest.MonkeyPatch, sha) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: sha)


def test_halt_marker_stamps_the_running_engine_only_when_resolvable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _engine(monkeypatch, ENGINE_A)
    stamped = hr.write_halt_marker(_dir(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)
    assert json.loads(stamped.read_text())[hr.HALT_ENGINE_FIELD] == ENGINE_A
    _engine(monkeypatch, None)
    bare = hr.write_halt_marker(_dir(tmp_path, "20261016T020000-bbbbbb"), halted="x", sizing_rel=SIZING)
    assert hr.HALT_ENGINE_FIELD not in json.loads(bare.read_text())


def test_ran_under_engine_reads_the_marker_stamp_and_ignores_resume_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    assert hr.ran_under_engine(d) is None
    _engine(monkeypatch, ENGINE_A)
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    (d / "resume.json").write_text(json.dumps({"engine_sha": ENGINE_B, "composed_by_engine_sha": ENGINE_B}), encoding="utf-8")
    assert hr.ran_under_engine(d) == ENGINE_A
    assert hr.mark_resumed(d) is True
    assert hr.ran_under_engine(d) == ENGINE_A
    _engine(monkeypatch, None)
    bare = _dir(tmp_path, "20261016T020000-bbbbbb")
    hr.write_halt_marker(bare, halted="x", sizing_rel=SIZING)
    (bare / "resume.json").write_text(json.dumps({"engine_sha": ENGINE_B}), encoding="utf-8")
    assert hr.ran_under_engine(bare) is None
    (bare / hr.HALTED_FILE).write_text(json.dumps({"status": "halted", "engine_sha": "nothex"}), encoding="utf-8")
    assert hr.ran_under_engine(bare) is None


@pytest.mark.parametrize("prior", ["halted", "resumed"])
def test_mark_superseded_by_refire_closes_a_halted_or_resumed_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior) -> None:
    _engine(monkeypatch, ENGINE_A)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    p = hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    if prior == "resumed":
        hr.mark_resumed(d)
    assert hr.mark_superseded_by_refire(d, prior_engine=ENGINE_A, engine=ENGINE_B, at="2026-11-18T00:00:00Z") is True
    data = json.loads(p.read_text())
    assert data["status"] == hr.STATUS_SUPERSEDED and data["halted"] == "x" and data[hr.HALT_ENGINE_FIELD] == ENGINE_A
    assert data[hr.SUPERSEDED_EVIDENCE_FIELD] == {
        "kind": hr.SUPERSEDED_BY_REFIRE, "prior_engine": ENGINE_A, "engine": ENGINE_B,
        "at": "2026-11-18T00:00:00Z", "kept_credit": False, "prior_status": prior,
    }
    assert hr.halted_run_for(tmp_path, SIZING) is None


def _successor(root: Path, run_id: str, *, started: bool = False, stage: str = "minted") -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase_at, write_run_stage_at

    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rd, stage)
    if started:
        assert stamp_plan_phase_at(rd) is True
    return rd


SUCCESSOR = "ask-20261016T030000-cccccc"


def _refire_closed(root: Path, prior: str, *, successor: object = SUCCESSOR) -> Path:
    d = _dir(root, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    if prior == "resumed":
        hr.mark_resumed(d)
    assert hr.mark_superseded_by_refire(d, prior_engine=None, engine=ENGINE_B, at="t", successor=successor) is True
    return d


@pytest.mark.parametrize("prior", ["halted", "resumed"])
def test_an_unlaunched_successor_voids_the_refire_close_and_the_prior_run_resumes(tmp_path: Path, prior) -> None:
    d = _refire_closed(tmp_path, prior)
    srd = _successor(tmp_path, SUCCESSOR)
    assert hr._read(d)["superseded_evidence"]["successor"] == SUCCESSOR
    assert hr.halted_run_for(tmp_path, SIZING) is None

    assert hr.halted_run_to_resume(tmp_path, SIZING) == d.name

    data = json.loads((d / hr.HALTED_FILE).read_text())
    assert data["status"] == hr.STATUS_HALTED and hr.SUPERSEDED_EVIDENCE_FIELD not in data
    assert data[hr.VOIDED_SUPERSEDE_FIELD]["kind"] == hr.SUPERSEDED_BY_REFIRE
    assert data[hr.VOIDED_SUPERSEDE_FIELD]["prior_status"] == prior
    assert hr.halted_run_for(tmp_path, SIZING) == d.name
    retired = json.loads((srd / hr.HALTED_FILE).read_text())
    assert retired["status"] == hr.STATUS_SUPERSEDED and retired["superseded_by"] == d.name


def test_a_started_or_staged_successor_keeps_the_refire_close(tmp_path: Path) -> None:
    d = _refire_closed(tmp_path, "halted")
    _successor(tmp_path, SUCCESSOR, started=True)
    assert hr.void_unstarted_supersede(tmp_path, SIZING) is None
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED
    _successor(tmp_path, SUCCESSOR, stage="staged")
    assert hr.void_unstarted_supersede(tmp_path, SIZING) is None
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def _minted_refire_closed(root: Path) -> Path:
    """A never-staged halt (not named minted-not-started) closed superseded-by-refire onto SUCCESSOR."""
    (root / ".git").mkdir(exist_ok=True)
    d = _dir(root, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert not hr.is_unstarted_mint_halt(d)
    assert hr.mark_superseded_by_refire(d, prior_engine=None, engine=ENGINE_B, at="t", successor=SUCCESSOR) is True
    return d


def _start(root: Path, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit import minted_run

    return minted_run._handler({"run_id": run_id, "action": "start"}, root / ".git")


def test_a_start_of_a_refire_closed_run_whose_successor_never_launched_is_not_past_minted(tmp_path: Path) -> None:
    d = _minted_refire_closed(tmp_path)
    _successor(tmp_path, SUCCESSOR)

    out = _start(tmp_path, d.name)

    assert "run-past-minted" not in (out["refusal"] or "")
    assert hr._read(d)["status"] == hr.STATUS_HALTED
    assert hr._read(d)[hr.VOIDED_SUPERSEDE_FIELD]["successor"] == SUCCESSOR


def test_a_start_of_a_refire_closed_run_whose_successor_started_stays_past_minted(tmp_path: Path) -> None:
    d = _minted_refire_closed(tmp_path)
    _successor(tmp_path, SUCCESSOR, started=True)

    out = _start(tmp_path, d.name)

    assert "run-past-minted" in out["refusal"]
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def test_a_start_of_a_prior_run_that_staged_voids_its_close_and_names_the_refire(tmp_path: Path) -> None:
    d = _minted_refire_closed(tmp_path)
    _successor(tmp_path, SUCCESSOR)
    (d / "run-stage.json").write_text(json.dumps({"stage": "commit", "staged_at": "t"}), encoding="utf-8")

    out = _start(tmp_path, d.name)

    assert out["refusal"] is None
    assert out["next_action"]["kind"] == "engine-ask-refire"
    assert hr._read(d)["status"] == hr.STATUS_HALTED


def test_a_start_never_voids_a_close_that_is_not_a_refire_close(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert hr.mark_superseded(d, hr._read(d), {"kind": "other", "successor": SUCCESSOR}) is True
    _successor(tmp_path, SUCCESSOR)

    assert "run-past-minted" in _start(tmp_path, d.name)["refusal"]
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def test_a_refire_close_with_no_successor_or_no_successor_record_stays_superseded(tmp_path: Path) -> None:
    d = _refire_closed(tmp_path, "halted", successor=None)
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None
    assert hr.stamp_refire_successor(d, SUCCESSOR) is True
    assert hr.stamp_refire_successor(d, "ask-other") is False  # stamp-once
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None  # the named successor has no run-stage record
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def _staged_successorless(root: Path, prior: str = "halted") -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    d = _refire_closed(root, prior, successor=None)
    write_run_stage_at(d, "staged")
    assert "staged_at" in json.loads((d / "run-stage.json").read_text())
    return d


@pytest.mark.parametrize("prior", ["halted", "resumed"])
def test_a_successorless_refire_close_of_a_staged_run_is_voided_and_resumed(tmp_path: Path, prior) -> None:
    d = _staged_successorless(tmp_path, prior)
    assert hr.halted_run_for(tmp_path, SIZING) is None

    assert hr.halted_run_to_resume(tmp_path, SIZING) == d.name

    data = json.loads((d / hr.HALTED_FILE).read_text())
    assert data["status"] == hr.STATUS_HALTED and hr.SUPERSEDED_EVIDENCE_FIELD not in data
    assert data[hr.VOIDED_SUPERSEDE_FIELD]["kind"] == hr.SUPERSEDED_BY_REFIRE
    assert hr.revive_unstarted_supersede(tmp_path, d.name) is False


def test_revive_unstarted_supersede_restores_a_staged_successorless_close(tmp_path: Path) -> None:
    d = _staged_successorless(tmp_path)

    assert hr.revive_unstarted_supersede(tmp_path, d.name) is True
    assert hr._read(d)["status"] == hr.STATUS_HALTED


@pytest.mark.parametrize("how", ["halted", "resumed", "landed", "resumes"])
def test_a_newer_run_holding_work_blocks_the_successorless_void(tmp_path: Path, how: str) -> None:
    d = _staged_successorless(tmp_path)
    newer = _dir(tmp_path, "20261016T020000-bbbbbb")
    hr.write_halt_marker(newer, halted="x", sizing_rel=SIZING)
    if how == "resumed":
        assert hr.mark_resumed(newer)
    elif how == "landed":
        assert hr.mark_landed(newer, "a" * 40)
    elif how == "resumes":
        assert hr.mark_superseded(newer, hr._read(newer), {"e": 1})
        (newer / "run.json").write_text(json.dumps({"resumed_from": d.name}), encoding="utf-8")

    assert hr.void_unstarted_supersede(tmp_path, SIZING, d.name) is None
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def test_a_successorless_close_of_a_never_staged_run_stays_superseded(tmp_path: Path) -> None:
    d = _refire_closed(tmp_path, "halted", successor=None)

    assert hr.void_unstarted_supersede(tmp_path, SIZING, d.name) is None
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def test_a_newer_halted_run_other_than_the_successor_blocks_the_void(tmp_path: Path) -> None:
    d = _refire_closed(tmp_path, "halted")
    _successor(tmp_path, SUCCESSOR)
    newer = _dir(tmp_path, "20261016T020000-bbbbbb")
    hr.write_halt_marker(newer, halted="x", sizing_rel=SIZING)

    assert hr.void_unstarted_supersede(tmp_path, SIZING) is None
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED
    assert hr.halted_run_to_resume(tmp_path, SIZING) == newer.name


def test_a_marker_that_is_not_a_refire_close_is_never_voided(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert hr.mark_superseded(d, hr._read(d), {"kind": "other", "successor": SUCCESSOR}) is True
    _successor(tmp_path, SUCCESSOR)
    assert hr.void_unstarted_supersede(tmp_path, SIZING, d.name) is None
    assert hr._read(d)["status"] == hr.STATUS_SUPERSEDED


def test_mark_superseded_by_refire_refuses_every_other_status(tmp_path: Path) -> None:
    absent = _dir(tmp_path, "20261016T010000-aaaaaa")
    assert hr.mark_superseded_by_refire(absent, prior_engine=None, engine=ENGINE_B, at="t") is False
    assert not (absent / hr.HALTED_FILE).exists()
    for i, close in enumerate((lambda rd: hr.mark_landed(rd, "c" * 40), lambda rd: hr.mark_closed(rd, "r", "t"),
                               lambda rd: hr.mark_superseded(rd, hr._read(rd), {"e": 1}))):
        d = _dir(tmp_path, f"2026101{i + 6}T010000-bbbbbb")
        p = hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
        assert close(d) is True
        before = p.read_bytes()
        assert hr.mark_superseded_by_refire(d, prior_engine=None, engine=ENGINE_B, at="t") is False
        assert p.read_bytes() == before


def test_mark_superseded_by_refire_leaves_the_lookup_index(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert hr._indexed_runs(tmp_path, SIZING) == {d.name}
    assert hr.mark_superseded_by_refire(d, prior_engine=None, engine=ENGINE_B, at="t") is True
    assert hr._indexed_runs(tmp_path, SIZING) == set()


def test_mark_landed_rewrites_only_a_halted_marker(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    sha = "a" * 40
    assert hr.mark_landed(d, sha) is False
    assert not (d / hr.HALTED_FILE).exists()
    p = hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert hr.mark_landed(d, sha) is True
    data = json.loads(p.read_text())
    assert data["status"] == hr.STATUS_LANDED and data["sha"] == sha and data["halted"] == "criterion_not_met"
    assert hr.halted_run_for(tmp_path, SIZING) is None
    assert hr.mark_landed(d, "b" * 40) is False
    assert json.loads(p.read_text())["sha"] == sha
    resumed = _dir(tmp_path, "20261016T020000-bbbbbb")
    hr.write_halt_marker(resumed, halted="x", sizing_rel=SIZING)
    hr.mark_resumed(resumed)
    before = (resumed / hr.HALTED_FILE).read_bytes()
    assert hr.mark_landed(resumed, sha) is True
    assert json.loads((resumed / hr.HALTED_FILE).read_text())["status"] == hr.STATUS_LANDED
    assert (resumed / hr.HALTED_FILE).read_bytes() != before
    running = _dir(tmp_path, "20261016T030000-cccccc")
    running.mkdir(parents=True)
    (running / hr.HALTED_FILE).write_text(json.dumps({"status": "running"}), encoding="utf-8")
    before = (running / hr.HALTED_FILE).read_bytes()
    assert hr.mark_landed(running, sha) is False
    assert (running / hr.HALTED_FILE).read_bytes() == before


def test_record_released_stamps_only_a_halted_marker(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    sha = "a" * 40
    assert hr.record_released(d, sha, "criterion-met-at-head") is False
    assert not (d / hr.HALTED_FILE).exists()
    p = hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert hr.record_released(d, sha, "criterion-met-at-head") is True
    data = json.loads(p.read_text())
    assert data[hr.HALT_RELEASED_FIELD] == {"reason": "criterion-met-at-head", "sha": sha}
    assert data["status"] == "halted"
    assert hr.halted_run_for(tmp_path, SIZING) == d.name
    for other in (hr.mark_resumed, lambda rd: hr.mark_landed(rd, sha)):
        other(d)
        before = p.read_bytes()
        assert hr.record_released(d, "b" * 40, "r") is False
        assert p.read_bytes() == before


def test_newest_dir_rule(tmp_path: Path) -> None:
    old = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(old, halted="x", sizing_rel=SIZING)
    newer = _dir(tmp_path, "20261016T020000-bbbbbb")
    newer.mkdir(parents=True)
    (newer / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    assert hr.halted_run_for(tmp_path, SIZING) is None


def test_a_sibling_sizing_with_an_extended_stem_does_not_shadow_the_newest_dir(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    hr.write_halt_marker(
        tmp_path / RECORD_DIR_ROOT / f"warp-{STEM}-slice-1-20261016T020000-bbbbbb",
        halted="x", sizing_rel="state/sizings/2026-10-16-foo-slice-1.yaml",
    )
    assert hr.halted_run_for(tmp_path, SIZING) == d.name


def test_a_marker_bound_to_the_same_stem_in_another_dir_resolves_and_is_rebound(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel="state/sizings/2026-11/2026-10-16-foo.yaml")
    assert hr.halted_run_to_resume(tmp_path, SIZING) == d.name
    assert json.loads((d / hr.HALTED_FILE).read_text())["sizing_rel"] == SIZING
    assert hr.halted_run_to_resume(tmp_path, SIZING, build=False) == d.name


def test_sizing_rel_mismatch(tmp_path: Path) -> None:
    hr.write_halt_marker(_dir(tmp_path, "20261016T010000-aaaaaa"), halted="x",
                         sizing_rel="state/sizings/other/2026-10-16-bar.yaml")
    assert hr.halted_run_for(tmp_path, SIZING) is None


def test_malformed_marker(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    d.mkdir(parents=True)
    (d / hr.HALTED_FILE).write_text("{not json", encoding="utf-8")
    assert hr.halted_run_for(tmp_path, SIZING) is None
    assert hr.mark_resumed(d) is False
    (d / hr.HALTED_FILE).write_text("[1]", encoding="utf-8")
    assert hr.halted_run_for(tmp_path, SIZING) is None


def test_missing_state_warp(tmp_path: Path) -> None:
    assert hr.halted_run_for(tmp_path, SIZING) is None


def _receipt(root, run_id, session_id) -> None:
    script = root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// s\n", encoding="utf-8")
    (script.parent / (script.name + ".emitted.json")).write_text(
        json.dumps({"session_id": session_id}), encoding="utf-8"
    )


def _live(monkeypatch, live_ids) -> None:
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid in live_ids)


def test_rebind_blocker_own_session_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, set())
    _receipt(tmp_path, "r1", "me")
    assert hr.rebind_blocker(tmp_path, "r1", "me") is None


def test_rebind_blocker_live_peer_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {"peer"})
    _receipt(tmp_path, "r1", "peer")
    assert hr.rebind_blocker(tmp_path, "r1", "me") is None


def test_rebind_blocker_dead_peer_is_emitter_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, set())
    _receipt(tmp_path, "r1", "peer")
    assert hr.rebind_blocker(tmp_path, "r1", "me") == "emitter-gone"


def test_rebind_blocker_missing_receipt_or_script_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, set())
    assert hr.rebind_blocker(tmp_path, "r1", "me") is None
    script = tmp_path / "scratch" / "warp" / "r1.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// s\n", encoding="utf-8")
    assert hr.rebind_blocker(tmp_path, "r1", "me") is None


def test_rebind_blocker_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    _live(monkeypatch, set())
    _receipt(tmp_path, "r1", "peer")
    monkeypatch.setattr(subprocess, "Popen", boom)
    assert hr.rebind_blocker(tmp_path, "r1", "me") == "emitter-gone"


def test_no_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=None)
    assert hr.halted_run_for(tmp_path, SIZING) is None
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert hr.halted_run_for(tmp_path, SIZING) == d.name
    assert hr.mark_resumed(d)


BASE = "a" * 40


def _ask(root, stamp):
    return root / RECORD_DIR_ROOT / f"ask-{stamp}"


def test_marker_without_base_is_byte_identical_and_with_base_carries_it(tmp_path: Path) -> None:
    def _body(path: Path) -> dict:
        marker = json.loads(path.read_text())
        assert marker.pop("resume_command") == halt_pauses.recovery_command_for(
            tmp_path, path.parent.name, SIZING, halted="x")
        marker.pop("next_action")
        marker.pop(hr.HALTED_AT_FIELD)
        return marker

    a = hr.write_halt_marker(_dir(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)
    b = hr.write_halt_marker(_dir(tmp_path, "20261016T020000-bbbbbb"), halted="x", sizing_rel=SIZING,
                             run_base_sha=None)
    assert _body(a) == _body(b)
    assert hr.HALT_RUN_BASE_FIELD not in json.loads(a.read_text())
    c = hr.write_halt_marker(_dir(tmp_path, "20261016T030000-cccccc"), halted="x", sizing_rel=SIZING,
                             run_base_sha=BASE)
    assert json.loads(c.read_text())[hr.HALT_RUN_BASE_FIELD] == BASE
    d = hr.write_halt_marker(_dir(tmp_path, "20261016T040000-dddddd"), halted="x", sizing_rel=SIZING,
                             run_base_sha="nothex")
    assert _body(d) == _body(a)


def test_halted_run_base_reader(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    assert hr.halted_run_base(d) is None
    d.mkdir(parents=True)
    (d / hr.HALTED_FILE).write_text("{bad", encoding="utf-8")
    assert hr.halted_run_base(d) is None
    (d / hr.HALTED_FILE).write_text(json.dumps({"run_base_sha": "xyz"}), encoding="utf-8")
    assert hr.halted_run_base(d) is None
    (d / hr.HALTED_FILE).write_text(json.dumps({"run_base_sha": 5}), encoding="utf-8")
    assert hr.halted_run_base(d) is None
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING, run_base_sha=BASE)
    assert hr.halted_run_base(d) == BASE


def test_ask_lookup_matches_newest_halted_ask(tmp_path: Path) -> None:
    hr.write_halt_marker(_ask(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)
    hr.write_halt_marker(_ask(tmp_path, "20261016T020000-bbbbbb"), halted="x", sizing_rel=SIZING)
    assert hr.halted_ask_run_for(tmp_path, SIZING) == "ask-20261016T020000-bbbbbb"


def test_ask_lookup_skips_mismatch_and_resumed(tmp_path: Path) -> None:
    hr.write_halt_marker(_ask(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)
    hr.write_halt_marker(_ask(tmp_path, "20261016T020000-bbbbbb"), halted="x",
                         sizing_rel="state/sizings/2026-10-16-other.yaml")
    done = _ask(tmp_path, "20261016T030000-cccccc")
    hr.write_halt_marker(done, halted="x", sizing_rel=SIZING)
    hr.mark_resumed(done)
    assert hr.halted_ask_run_for(tmp_path, SIZING) == "ask-20261016T010000-aaaaaa"


def test_ask_dir_older_than_sizing_date_is_not_read(tmp_path: Path) -> None:
    hr.write_halt_marker(_ask(tmp_path, "20261015T230000-aaaaaa"), halted="x", sizing_rel=SIZING)
    assert hr.halted_ask_run_for(tmp_path, SIZING) is None


def test_a_newer_warp_run_supersedes_the_ask_run(tmp_path: Path) -> None:
    hr.write_halt_marker(_ask(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)
    _dir(tmp_path, "20261016T020000-bbbbbb").mkdir(parents=True)
    assert hr.halted_ask_run_for(tmp_path, SIZING) is None


def test_an_older_warp_run_does_not_supersede_the_ask_run(tmp_path: Path) -> None:
    _dir(tmp_path, "20261016T010000-aaaaaa").mkdir(parents=True)
    hr.write_halt_marker(_ask(tmp_path, "20261016T020000-bbbbbb"), halted="x", sizing_rel=SIZING)
    assert hr.halted_ask_run_for(tmp_path, SIZING) == "ask-20261016T020000-bbbbbb"


def test_undated_sizing_name_returns_none(tmp_path: Path) -> None:
    rel = "state/sizings/foo.yaml"
    hr.write_halt_marker(_ask(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=rel)
    assert hr.halted_ask_run_for(tmp_path, rel) is None


def test_halt_marker_carries_the_given_reason_else_the_kind_reason(tmp_path: Path) -> None:
    import json

    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, write_halt_marker

    with_reason = write_halt_marker(tmp_path / "a", halted="dependents_unstarted", sizing_rel=None, reason="A: half")
    assert json.loads(with_reason.read_text(encoding="utf-8"))["reason"] == "A: half"
    without = write_halt_marker(tmp_path / "b", halted="dependents_unstarted", sizing_rel=None)
    assert json.loads((tmp_path / "b" / HALTED_FILE).read_text(encoding="utf-8"))["reason"] == (
        "dependent rows were never started"
    )


def test_a_later_halt_of_one_run_rewrites_reason_and_next_action(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, write_halt_marker

    rd = tmp_path / "run"
    first = {"kind": "refire", "run_id": "run", "detail": "first"}
    write_halt_marker(rd, halted="dependents_unstarted", sizing_rel=None, reason="first reason", next_action=first,
                      marker_only=True)
    marker = json.loads((rd / HALTED_FILE).read_text(encoding="utf-8"))
    assert "first reason" in marker["reason"]
    write_halt_marker(rd, halted="staged_stall", sizing_rel=None, reason="second reason", marker_only=True)
    marker = json.loads((rd / HALTED_FILE).read_text(encoding="utf-8"))
    assert "second reason" in marker["reason"] and "first reason" not in marker["reason"]
    assert "next_action" not in marker
    assert marker["halted"] == "staged_stall"


def test_a_fire_ended_rehalt_replaces_the_earlier_reason_and_next_action(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, rehalt_if_resumer_dead

    rd = tmp_path / RECORD_DIR_ROOT / "run-1"
    rd.mkdir(parents=True)
    (rd / HALTED_FILE).write_text(json.dumps({
        "status": "resumed", "halted": "dependents_unstarted", "reason": "earlier reason",
        "next_action": {"kind": "refire", "run_id": "run-1"}, "sizing_rel": None,
    }), encoding="utf-8")
    assert rehalt_if_resumer_dead(tmp_path, "run-1", "the fire ended") is True
    marker = json.loads((rd / HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "fire_ended"
    assert marker["reason"] == "the fire ended"
    assert "next_action" not in marker


def test_a_reopened_landed_run_carries_the_tripwire_reason_not_the_earlier_one(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, reopen_red

    rd = tmp_path / "run"
    rd.mkdir()
    (rd / HALTED_FILE).write_text(json.dumps({
        "status": "landed", "reason": "earlier reason", "next_action": {"kind": "refire"}, "sizing_rel": None,
    }), encoding="utf-8")
    reopen_red(rd, "a" * 40, ["red-1"])
    marker = json.loads((rd / HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["halted"] == "post_land_tripwire_red"
    assert marker["reason"] == "a tripwire went red after the run landed" and "next_action" not in marker


def test_halt_marker_carries_held_rows_only_when_given(tmp_path: Path) -> None:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_HELD_ROWS_FIELD
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker

    rows = [{"id": "X1", "reason": "performer em"}]
    given = write_halt_marker(tmp_path / "a", halted="ledger_check", sizing_rel=None, held_rows=rows)
    assert json.loads(given.read_text(encoding="utf-8"))[HALT_HELD_ROWS_FIELD] == rows
    bare = write_halt_marker(tmp_path / "b", halted="ledger_check", sizing_rel=None)
    assert HALT_HELD_ROWS_FIELD not in json.loads(bare.read_text(encoding="utf-8"))


def _indexed(root) -> dict[str, str]:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    return idx.withheld_by_path(root)


def test_index_follows_record_withheld_then_mark_resumed(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert hr.record_withheld(d, {"a.py": "r", "DELIVERY.md": "r"}) is True
    assert _indexed(tmp_path) == {"a.py": d.name, "DELIVERY.md": d.name}
    assert hr.mark_resumed(d) is True
    assert _indexed(tmp_path) == {}


def test_reopen_red_rewrites_a_landed_marker_as_halted(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-cccccc")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert hr.mark_landed(d, "a" * 40) is True
    assert hr.halted_run_for(tmp_path, SIZING) is None
    path = hr.reopen_red(d, "b" * 40, ["test_x"])
    marker = json.loads(path.read_text())
    assert (marker["status"], marker["halted"], marker["sha"], marker["reds"]) == (
        "halted", hr.HALT_POST_LAND_TRIPWIRE_RED, "b" * 40, ["test_x"],
    )
    assert marker["sizing_rel"] == SIZING
    assert hr.halted_run_for(tmp_path, SIZING) == d.name
    assert json.loads((d / "run-stage.json").read_text())["stage"] == "halted"


def test_reopen_red_writes_a_marker_when_absent(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-dddddd")
    d.mkdir(parents=True)
    path = hr.reopen_red(d, "c" * 40, ["t1", "t2"])
    written = json.loads(path.read_text())
    assert written.pop(hr.HALTED_AT_FIELD)
    assert written == {
        "status": "halted", "halted": hr.HALT_POST_LAND_TRIPWIRE_RED, "sha": "c" * 40, "reds": ["t1", "t2"],
        "reason": hr.halt_reason_for(hr.HALT_POST_LAND_TRIPWIRE_RED), "test_leg": NO_LEG_STAMP,
    }


@pytest.mark.parametrize("status", ["halted", "resumed", "closed", "superseded"])
def test_reopen_red_keeps_any_other_status_and_adds_reds(tmp_path: Path, status: str) -> None:
    d = _dir(tmp_path, "20261016T010000-eeeeee")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    marker = json.loads((d / hr.HALTED_FILE).read_text())
    (d / hr.HALTED_FILE).write_text(json.dumps({**marker, "status": status}), encoding="utf-8")
    after = json.loads(hr.reopen_red(d, "d" * 40, ["t"]).read_text())
    assert after["status"] == status
    assert after["halted"] == "criterion_not_met"
    assert after["reds"] == ["t"]
    assert "sha" not in after


def test_reopen_red_never_raises_on_an_unwritable_record_dir(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    assert hr.reopen_red(blocker / "run", "e" * 40, ["t"]) == blocker / "run" / hr.HALTED_FILE


def test_index_follows_mark_landed(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-bbbbbb")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    hr.record_withheld(d, {"a.py": "r"})
    assert _indexed(tmp_path) == {"a.py": d.name}
    assert hr.mark_landed(d, "a" * 40) is True
    assert _indexed(tmp_path) == {}


def _live_row_present(root, run_id) -> bool:
    from coordinator_core.ops.dispatch_emit import live_run_index as lri

    path = lri.index_path(root)
    return path is not None and run_id in lri._load(root, path)


@pytest.fixture
def _live_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core import _settings_home

    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "ml-home")
    (tmp_path / ".git").mkdir()
    return tmp_path


@pytest.mark.parametrize("how", ["resumed", "superseded", "landed", "closed"])
def test_marker_leaving_halted_drops_the_live_run_row(_live_root, how) -> None:
    tmp_path = _live_root
    from coordinator_core.ops.dispatch_emit import live_run_index as lri

    d = _dir(tmp_path, "20261016T010000-eeeeee")
    peer = _dir(tmp_path, "20261016T020000-ffffff")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert lri.stage(tmp_path, d.name, ["a.py"], 1.0) and lri.stage(tmp_path, peer.name, ["b.py"], 1.0)
    assert _live_row_present(tmp_path, d.name)
    if how == "resumed":
        assert hr.mark_resumed(d)
    elif how == "superseded":
        assert hr.mark_superseded(d, hr._read(d), {"e": 1})
    elif how == "landed":
        assert hr.mark_landed(d, "a" * 40)
    else:
        assert hr.mark_closed(d, "gone", "2026-11-03T00:00:00Z")
    assert not _live_row_present(tmp_path, d.name)
    assert _live_row_present(tmp_path, peer.name)


def test_a_refused_transition_keeps_the_live_run_row(_live_root) -> None:
    tmp_path = _live_root
    from coordinator_core.ops.dispatch_emit import live_run_index as lri

    d = _dir(tmp_path, "20261016T010000-aabbcc")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    lri.stage(tmp_path, d.name, ["a.py"], 1.0)
    assert hr.mark_superseded(d, {"status": "halted", "other": 1}, {"e": 1}) is False
    assert hr.mark_closed(d, "", "t") is False
    assert _live_row_present(tmp_path, d.name)


def test_nothing_withheld_or_not_halted_leaves_index_untouched(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-cccccc")
    assert hr.record_withheld(d, {"a.py": "r"}) is False
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    assert hr.record_withheld(d, {}) is False
    assert _indexed(tmp_path) == {}


def test_worktree_rooted_record_dir_indexes_in_that_checkout(tmp_path: Path) -> None:
    main, wt = tmp_path / "main", tmp_path / "wt"
    d = _dir(wt, "20261016T010000-dddddd")
    hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING)
    hr.record_withheld(d, {"a.py": "r"})
    assert _indexed(wt) == {"a.py": d.name}
    assert _indexed(main) == {}


def test_read_strict_absent_is_none_and_corrupt_raises(tmp_path: Path) -> None:
    import pytest

    assert hr.read_strict(tmp_path) is None
    (tmp_path / hr.HALTED_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        hr.read_strict(tmp_path)
    assert hr._read(tmp_path) is None
    (tmp_path / hr.HALTED_FILE).write_text('{"status": "halted"}', encoding="utf-8")
    assert hr.read_strict(tmp_path) == {"status": "halted"}


def test_halted_withheld_strict_absent_is_empty(tmp_path: Path) -> None:
    assert hr.halted_withheld_strict(tmp_path / "ask-x") == {}
    assert hr.read_strict_run(tmp_path) is None


def test_halted_withheld_strict_reads_the_withheld_map(tmp_path: Path) -> None:
    hr.write_halt_marker(tmp_path, halted="x", sizing_rel="s.yaml")
    assert hr.record_withheld(tmp_path, {"a.py": "dirty"})
    assert hr.halted_withheld_strict(tmp_path) == {"a.py": "dirty"}


def test_corrupt_marker_raises_with_the_run_dir_reason(tmp_path: Path) -> None:
    import pytest

    run = tmp_path / "ask-20260101T000000-abcdef"
    run.mkdir()
    (run / hr.HALTED_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(hr.UnreadableHaltRecord) as exc:
        hr.halted_withheld_strict(run)
    assert exc.value.run_id == run.name
    assert exc.value.reason == f"unreadable-halt-record:{run.name}"
    assert isinstance(exc.value, ValueError)
    assert hr.halted_withheld(run) == {}


def test_non_object_marker_raises(tmp_path: Path) -> None:
    import pytest

    (tmp_path / hr.HALTED_FILE).write_text("[1]", encoding="utf-8")
    with pytest.raises(hr.UnreadableHaltRecord) as exc:
        hr.read_strict_run(tmp_path)
    assert exc.value.reason == f"unreadable-halt-record:{tmp_path.name}"


def test_a_halt_schedules_the_resume_build_with_root_and_run_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(hr, "_RESUME_SPAWNER", lambda root, run_id: calls.append((root, run_id)))
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert calls == [(tmp_path, d.name)]


def test_a_failing_spawner_never_fails_the_halt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(root, run_id):
        raise OSError("no spawn")

    monkeypatch.setattr(hr, "_RESUME_SPAWNER", boom)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    assert hr.write_halt_marker(d, halted="x", sizing_rel=SIZING) == d / hr.HALTED_FILE


def test_no_real_process_is_spawned_under_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops.ceremony.detached_spawn as ds

    monkeypatch.setattr(hr, "_RESUME_SPAWNER", None)
    monkeypatch.setattr(ds, "spawn_detached", lambda *a, **k: pytest.fail("spawned"))
    hr.write_halt_marker(_dir(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)


def _no_scan(monkeypatch, root) -> None:
    real = hr.os.scandir

    # hr.os is the process-wide os module: refuse only halted_run's own scans, or tmp_path
    # teardown fixtures that list the tree trip it.
    def refuse(path: str = ".", *a, **k) -> "_ScandirIterator[str]":
        if str(path).startswith(str(root)) and sys._getframe(1).f_globals.get("__name__") == hr.__name__:
            raise AssertionError("scanned a run dir listing")
        return real(path, *a, **k)

    monkeypatch.setattr(hr.os, "scandir", refuse)


def test_a_sizing_with_no_indexed_run_answers_none_without_scanning_run_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hr.write_halt_marker(_ask(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel="state/sizings/2026-10-16-other.yaml")
    reads = _count_reads(monkeypatch)
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None
    assert reads == []


def _halt_corpus(root, count) -> None:
    """`count` halted ask runs of other sizings, written straight to disk (no index)."""
    other = "state/sizings/2026-10-16-other.yaml"
    for n in range(count):
        d = _ask(root, f"20261016T{n // 3600 % 24:02d}{n // 60 % 60:02d}{n % 60:02d}-{n:06x}")
        d.mkdir(parents=True)
        (d / hr.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": "x", "sizing_rel": other}), encoding="utf-8")


def _count_reads(monkeypatch):
    reads = []
    real = hr._read
    monkeypatch.setattr(hr, "_read", lambda d: reads.append(Path(d).name) or real(d))
    return reads


def test_a_sizing_with_no_halt_in_a_large_corpus_reads_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt_corpus(tmp_path, 500)
    reads = _count_reads(monkeypatch)
    assert hr.halted_run_to_resume(tmp_path, SIZING, build=False) is None
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None
    assert reads == []
    assert not (tmp_path / hr.LOOKUP_INDEX_DIR).exists()


def test_the_hook_path_with_no_index_still_finds_a_warp_halt_by_prefix(tmp_path: Path) -> None:
    _halt_corpus(tmp_path, 20)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    d.mkdir(parents=True)
    (d / hr.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": "x", "sizing_rel": SIZING}), encoding="utf-8")
    assert hr.halted_run_to_resume(tmp_path, SIZING, build=False) == d.name


def test_the_ask_lookup_reads_only_indexed_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in range(5):
        hr.write_halt_marker(_ask(tmp_path, f"20261016T0{n}0000-aaaaa{n}"), halted="x", sizing_rel="state/sizings/2026-10-16-other.yaml")
    ask = _ask(tmp_path, "20261016T090000-bbbbbb")
    hr.write_halt_marker(ask, halted="x", sizing_rel=SIZING)
    reads = []
    real = hr._read
    monkeypatch.setattr(hr, "_read", lambda d: reads.append(Path(d).name) or real(d))
    assert hr.halted_run_to_resume(tmp_path, SIZING) == ask.name
    assert reads == [ask.name]


@pytest.mark.parametrize("leave", ["resumed", "landed", "closed"])
def test_the_index_drops_a_run_whose_marker_left_halted(tmp_path: Path, leave) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    assert hr.halted_run_to_resume(tmp_path, SIZING) == d.name
    {
        "resumed": lambda: hr.mark_resumed(d),
        "landed": lambda: hr.mark_landed(d, "c" * 40),
        "closed": lambda: hr.mark_closed(d, "gone", "2026-10-16T00:00:00Z"),
    }[leave]()
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None


def test_a_newer_run_past_minted_still_supersedes_an_indexed_halt(tmp_path: Path) -> None:
    old = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(old, halted="x", sizing_rel=SIZING)
    assert hr.halted_run_to_resume(tmp_path, SIZING) == old.name
    newer = _dir(tmp_path, "20261016T020000-bbbbbb")
    newer.mkdir(parents=True)
    (newer / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    assert hr.halted_run_to_resume(tmp_path, SIZING) is None


def test_a_resumed_run_whose_resumer_died_unstaged_is_halted_again_through_the_index(tmp_path: Path) -> None:
    old = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(old, halted="x", sizing_rel=SIZING)
    hr.mark_resumed(old)
    _dir(tmp_path, "20261016T020000-bbbbbb").mkdir(parents=True)  # a minted-only shell
    assert hr.halted_run_to_resume(tmp_path, SIZING) == old.name
    assert json.loads((old / hr.HALTED_FILE).read_text())["status"] == "halted"


def test_rag_corpus_down_marker_carries_the_restore_message_in_a_refire_envelope(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.rag_use import RESTORE_MESSAGE

    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    data = json.loads(hr.write_halt_marker(d, halted="rag_corpus_down", sizing_rel=SIZING).read_text())
    assert data["next_action"]["detail"] == RESTORE_MESSAGE
    assert data["next_action"]["kind"] == "refire"
    other_dir = _dir(tmp_path, "20261016T020000-bbbbbb")
    other = json.loads(hr.write_halt_marker(other_dir, halted="criterion_not_met", sizing_rel=SIZING).read_text())
    assert other["next_action"]["kind"] == "refire" and "dispatch.resume_paused" not in other["resume_command"]


def test_judge_missing_marker_carries_a_judge_leg_refire_envelope(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    data = json.loads(hr.write_halt_marker(d, halted="judge_missing", sizing_rel=SIZING).read_text())
    assert data["next_action"]["kind"] == "refire"
    assert "re-run the judge leg" in data["next_action"]["detail"]
    bare = json.loads(hr.write_halt_marker(_dir(tmp_path, "20261016T020000-bbbbbb"), halted="judge_missing", sizing_rel=None).read_text())
    assert "next_action" not in bare


def test_citation_unbacked_marker_names_the_unbacked_citations_through_its_reason(tmp_path: Path) -> None:
    reason = "docs-check citations the run does not back: [rag: project_symbol FooBar]"
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    data = json.loads(hr.write_halt_marker(d, halted="citation_unbacked", sizing_rel=SIZING, reason=reason).read_text())
    assert data["reason"] == reason
    assert data["next_action"]["kind"] == "refire" and "dispatch.resume_paused" not in data["resume_command"]


def _split_fixture(tmp_path, *, lock_newer: bool = True, build_script: bool = True) -> None:
    import os

    pkg = tmp_path / "control" / "server"
    (pkg / "dist").mkdir(parents=True)
    (pkg / "node_modules").mkdir()
    manifest = {"name": "example-game-repo-server", "main": "dist/index.js"}
    if build_script:
        manifest["scripts"] = {"build": "tsc"}
    (pkg / "package.json").write_text(json.dumps(manifest))
    entry, lock = pkg / "dist" / "index.js", pkg / "node_modules" / ".package-lock.json"
    entry.write_text("")
    lock.write_text("{}")
    old, new = 1_700_000_000, 1_700_001_000
    os.utime(entry, (old if lock_newer else new,) * 2)
    os.utime(lock, (new if lock_newer else old,) * 2)


def test_a_split_dependency_tree_is_named_as_live_breakage(tmp_path: Path) -> None:
    _split_fixture(tmp_path)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    data = json.loads(hr.write_halt_marker(d, halted="ledger-check", sizing_rel=SIZING).read_text())
    assert [(s["package_dir"], s["package_name"]) for s in data["live_breakage"]] == [("control/server", "example-game-repo-server")]


def test_no_split_or_no_build_script_leaves_the_marker_without_live_breakage(tmp_path: Path) -> None:
    _split_fixture(tmp_path, lock_newer=False)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    assert "live_breakage" not in json.loads(hr.write_halt_marker(d, halted="x", sizing_rel=SIZING).read_text())


def test_a_newer_lockfile_without_a_build_script_is_not_a_split(tmp_path: Path) -> None:
    _split_fixture(tmp_path, build_script=False)
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    assert "live_breakage" not in json.loads(hr.write_halt_marker(d, halted="x", sizing_rel=SIZING).read_text())


def test_write_halt_marker_with_500_halted_runs_under_the_500ms_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from coordinator_core.ops.dispatch_emit import halt_split_tree as hst

    for i in range(500):
        d = _dir(tmp_path, f"20261016T{i:06d}-aaaaaa")
        d.mkdir(parents=True)
        (d / hr.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": "x", "sizing_rel": SIZING}))
    # Wide non-skipped fan-out: unbounded, the repo-tree walk visits 1 + 80 + 80*80 package dirs.
    for i in range(80):
        for j in range(80):
            (tmp_path / f"pkg{i:03d}" / f"s{j:03d}").mkdir(parents=True)
    for corpus in ("archive", "docs", ".coordinator-local"):
        for i in range(60):
            (tmp_path / corpus / f"c{i}" / "n").mkdir(parents=True)
    visited = []
    real = hst._check_package
    monkeypatch.setattr(hst, "_check_package", lambda p: (visited.append(p), real(p))[1])
    target = _dir(tmp_path, "20261017T010000-bbbbbb")
    start = time.process_time()
    hr.write_halt_marker(target, halted="x", sizing_rel=SIZING)
    assert time.process_time() - start < 0.5
    assert len(visited) <= 1 + 32 + 32 * 32


def test_a_split_alerts_the_live_gem_once_and_no_holder_means_no_alert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import nomination
    from coordinator_core.ops.dispatch_emit import halt_split_tree as hst

    _split_fixture(tmp_path)
    calls = []
    monkeypatch.setattr(hst, "_ALERT_SENDER", lambda name, text: calls.append((name, text)))
    monkeypatch.setattr(nomination, "identify", lambda root: {"state": "live", "holder": {"name": "gem-1"}})
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="ledger-check", sizing_rel=SIZING)
    assert len(calls) == 1 and calls[0][0] == "gem-1"
    assert d.name in calls[0][1] and "control/server" in calls[0][1]

    calls.clear()
    monkeypatch.setattr(nomination, "identify", lambda root: {"state": "none"})
    fresh = _dir(tmp_path, "20261016T020000-bbbbbb")
    data = json.loads(hr.write_halt_marker(fresh, halted="ledger-check", sizing_rel=SIZING).read_text())
    assert calls == [] and data["live_breakage"]


def test_a_split_halt_spawns_no_real_process_under_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops.ceremony.detached_spawn as ds
    from coordinator_core.group_em import nomination

    _split_fixture(tmp_path)
    monkeypatch.setattr(nomination, "identify", lambda root: {"state": "live", "holder": {"name": "gem-1"}})
    monkeypatch.setattr(ds, "spawn_detached", lambda *a, **k: pytest.fail("spawned"))
    hr.write_halt_marker(_dir(tmp_path, "20261016T010000-aaaaaa"), halted="x", sizing_rel=SIZING)


def test_a_rehalt_over_the_same_split_does_not_realert_but_a_changed_split_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from coordinator_core.group_em import nomination
    from coordinator_core.ops.dispatch_emit import halt_split_tree as hst

    _split_fixture(tmp_path)
    calls = []
    monkeypatch.setattr(hst, "_ALERT_SENDER", lambda name, text: calls.append(name))
    monkeypatch.setattr(nomination, "identify", lambda root: {"state": "live", "holder": {"name": "gem-1"}})
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="ledger-check", sizing_rel=SIZING)
    hr.write_halt_marker(d, halted="ledger-check", sizing_rel=SIZING)
    assert len(calls) == 1
    lock = tmp_path / "control" / "server" / "node_modules" / ".package-lock.json"
    os.utime(lock, (1_700_002_000,) * 2)
    hr.write_halt_marker(d, halted="ledger-check", sizing_rel=SIZING)
    assert len(calls) == 2


def test_unstarted_mint_halt_reads_the_real_marker_and_stage(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    hr.write_halt_marker(d, halted="minted, not started: dispatch.minted_run start x (no receipt)", sizing_rel=None)
    assert hr.is_unstarted_mint_halt(d) is True
    assert hr._is_shell(d) is False


def test_unstarted_mint_halt_refuses_other_halts_and_staged_runs(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    hr.write_halt_marker(other, halted="emit_refused", sizing_rel=None)
    assert hr.is_unstarted_mint_halt(other) is False
    staged = tmp_path / "staged"
    staged.mkdir()
    hr.write_halt_marker(staged, halted="minted, not started: x", sizing_rel=None)
    stage_file = staged / "run-stage.json"
    data = json.loads(stage_file.read_text(encoding="utf-8"))
    stage_file.write_text(json.dumps({**data, "staged_at": "2026-11-15T00:00:00Z"}), encoding="utf-8")
    assert hr.is_unstarted_mint_halt(staged) is False
    assert hr.is_unstarted_mint_halt(tmp_path / "absent-run") is False


def test_halt_marker_stamps_the_leg_it_read_once_and_carries_its_fixture_edits(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-bbbbbb")
    d.mkdir(parents=True)
    edits = [{"test": "t.py::test_a", "path": "t.py"}]
    (d / "test-leg.json").write_text(json.dumps({
        "measured_at": "2026-10-16T01:00:00+00:00", "head_sha": "a" * 40, hr.HALT_FIXTURE_EDITS_KEY: edits,
    }), encoding="utf-8")
    written = json.loads(hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING).read_text())
    assert written["test_leg"]["measured_at"] == "2026-10-16T01:00:00+00:00"
    assert written["test_leg"]["head_sha"] == "a" * 40
    assert written["test_leg"]["stale"] is True
    assert written[hr.HALT_FIXTURE_EDITS_FIELD] == edits


def test_halt_marker_reads_a_non_object_leg_as_no_leg(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-cccccc")
    d.mkdir(parents=True)
    (d / "test-leg.json").write_text("[1]", encoding="utf-8")
    written = json.loads(hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING).read_text())
    assert written["test_leg"] == NO_LEG_STAMP
    assert hr.HALT_FIXTURE_EDITS_FIELD not in written


def test_stage_wait_park_records_its_blockers_a_reason_and_a_refire_envelope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait
    from coordinator_core.ops.dispatch_emit.halt_refire import is_refire_next_action

    monkeypatch.setattr(stage_wait, "read", lambda root, run_id: {"blockers": ["warp-b-20261016T000000-bbbbbb"], "started": False})
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    written = json.loads(hr.write_halt_marker(d, halted="parked", sizing_rel=SIZING, next_action="engine resumes later").read_text())
    assert written[hr.HALT_WAITS_ON_FIELD] == ["warp-b-20261016T000000-bbbbbb"]
    assert "warp-b-20261016T000000-bbbbbb" in written["reason"]
    assert is_refire_next_action(written["next_action"])
    assert written["next_action"]["detail"] == "engine resumes later"


def test_stop_after_park_waits_on_the_plan_stop_and_a_started_wait_record_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait

    monkeypatch.setattr(stage_wait, "read", lambda root, run_id: {"blockers": ["warp-b-20261016T000000-bbbbbb"], "started": True})
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    written = json.loads(hr.write_halt_marker(d, halted="parked", sizing_rel=SIZING, plan_rel="docs/plans/p.md", reason="mine").read_text())
    assert written[hr.HALT_WAITS_ON_FIELD] == {"stop_after": "plan"}
    assert written["reason"] == "mine"
    assert "docs/plans/p.md" in written["next_action"]["detail"]


def test_a_non_parked_halt_carries_no_waits_on_and_the_refire_as_its_next_action(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T010000-aaaaaa")
    written = json.loads(hr.write_halt_marker(d, halted="criterion_not_met", sizing_rel=SIZING).read_text())
    assert hr.HALT_WAITS_ON_FIELD not in written
    assert written["next_action"]["kind"] == "refire" and "dispatch.resume_paused" not in written["resume_command"]


def _repo(parent: Path, name: str) -> Path:
    repo = parent / name
    (repo / ".git").mkdir(parents=True)
    return repo


def _spawns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The real scheduling path with the spawn recorded: `canon` is the enrolled repo, no seam, no pytest guard.

    Call it inside the test: pytest re-sets `PYTEST_CURRENT_TEST` when the call phase starts."""
    import coordinator_core.ops.ceremony.detached_spawn as ds

    canon = _repo(tmp_path, "canon")
    calls: list = []
    monkeypatch.setattr(hr, "_RESUME_SPAWNER", None)
    monkeypatch.setattr(hr, "_enrolled_roots", lambda: [canon])
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(ds, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    return canon, calls


def test_a_burst_of_halts_spawns_at_most_the_cap_of_resume_builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canon, calls = _spawns(tmp_path, monkeypatch)
    for n in range(25):
        hr.write_halt_marker(_dir(canon, f"20261016T0100{n:02d}-aaaa{n:02d}"), halted="x", sizing_rel=SIZING)
    assert len(calls) == hr.MAX_CONCURRENT_RESUME_BUILDS


def test_a_finished_build_frees_its_slot_for_the_next_halt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_build as hrb

    canon, calls = _spawns(tmp_path, monkeypatch)
    for n in range(hr.MAX_CONCURRENT_RESUME_BUILDS + 1):
        hr.write_halt_marker(_dir(canon, f"20261016T0100{n:02d}-aaaa{n:02d}"), halted="x", sizing_rel=SIZING)
    assert len(calls) == hr.MAX_CONCURRENT_RESUME_BUILDS
    root, run_id, slot = calls[0][2]
    monkeypatch.setattr(hrb, "build", lambda *a, **k: None)
    assert hrb.main([root, run_id, slot]) == 0
    assert not Path(slot).exists()
    hr.write_halt_marker(_dir(canon, "20261016T020000-bbbbbb"), halted="x", sizing_rel=SIZING)
    assert len(calls) == hr.MAX_CONCURRENT_RESUME_BUILDS + 1


def test_a_slot_whose_child_lives_is_held_past_the_ttl_and_a_dead_childs_slot_is_taken_over(tmp_path: Path) -> None:
    import os

    root = _repo(tmp_path, "canon")
    first = hr._claim_build_slot(root, 0.0, 300.0)
    second = hr._claim_build_slot(root, 0.0, 300.0)
    assert first and second and hr._claim_build_slot(root, 10_000.0, 300.0) is not None  # unstamped and past TTL: taken over
    hr.stamp_build_slot(first, os.getpid())
    hr.stamp_build_slot(second, os.getpid())
    assert hr._claim_build_slot(root, 10_000.0, 300.0) is None  # live pid holds past the TTL
    first.write_text("0.0 99999999", encoding="utf-8")
    assert hr._claim_build_slot(root, 10_000.0, 300.0) == first  # dead pid: taken over


def test_a_build_child_unlinks_only_a_file_in_the_slots_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_build as hrb

    monkeypatch.setattr(hrb, "build", lambda *a, **k: None)
    stray = tmp_path / "stray.txt"
    stray.write_text("keep", encoding="utf-8")
    assert hrb.main([str(tmp_path), "20261016T010000-aaaaaa", str(stray)]) == 0
    assert stray.exists()


def test_a_second_halt_of_a_run_already_being_built_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canon, calls = _spawns(tmp_path, monkeypatch)
    d = _dir(canon, "20261016T010000-aaaaaa")
    hr.write_halt_marker(d, halted="x", sizing_rel=SIZING)
    hr.write_halt_marker(d, halted="y", sizing_rel=SIZING)
    assert len(calls) == 1


def test_a_halt_over_the_cap_releases_its_run_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canon, calls = _spawns(tmp_path, monkeypatch)
    for n in range(hr.MAX_CONCURRENT_RESUME_BUILDS):
        hr.write_halt_marker(_dir(canon, f"20261016T0100{n:02d}-aaaa{n:02d}"), halted="x", sizing_rel=SIZING)
    over = _dir(canon, "20261016T020000-bbbbbb")
    hr.write_halt_marker(over, halted="x", sizing_rel=SIZING)
    assert len(calls) == hr.MAX_CONCURRENT_RESUME_BUILDS
    assert not (over / "resume.building").exists()


def test_a_halt_under_a_root_that_is_not_the_enrolled_repo_spawns_and_alerts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_split_tree as hst

    canon, calls = _spawns(tmp_path, monkeypatch)
    fixture = _repo(tmp_path, "scratch-sibling-clone")
    alerts: list = []
    monkeypatch.setattr(hst, "_ALERT_SENDER", None)
    monkeypatch.setattr(hr, "alert_live_gem", lambda *a: alerts.append(a))
    _split_fixture(fixture)
    for n in range(25):
        hr.write_halt_marker(_dir(fixture, f"20261016T0100{n:02d}-aaaa{n:02d}"), halted="x", sizing_rel=SIZING)
    assert calls == [] and alerts == []
    assert not list(fixture.rglob("halt-resume-slots"))

    _split_fixture(canon)
    hr.write_halt_marker(_dir(canon, "20261016T030000-cccccc"), halted="x", sizing_rel=SIZING)
    assert len(calls) == 1 and len(alerts) == 1


def test_own_repo_matches_only_a_checkout_sharing_an_enrolled_common_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canon = _repo(tmp_path, "canon")
    other = _repo(tmp_path, "other")
    monkeypatch.setattr(hr, "_enrolled_roots", lambda: [canon])
    assert hr.own_repo(canon) is True
    assert hr.own_repo(other) is False
    assert hr.own_repo(tmp_path / "missing") is False


def test_a_stage_relay_gap_halt_records_a_refire_next_action(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halt_refire import is_refire_next_action

    d = _dir(tmp_path, "20261016T030000-cccccc")
    reason = f"{hr.STAGE_RELAY_GAP_PREFIX}: manifest_handle"
    written = json.loads(hr.write_halt_marker(d, halted="refused", sizing_rel=SIZING, reason=reason).read_text())
    action = written[hr.HALT_NEXT_ACTION_FIELD]
    assert is_refire_next_action(action)
    assert action["resume"]["run_id"] == d.name
    assert SIZING in action["call"]


def test_a_halt_that_is_not_a_relay_gap_records_the_terminality_refire(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T040000-dddddd")
    written = json.loads(hr.write_halt_marker(d, halted="refused", sizing_rel=SIZING, reason="stage refused: x").read_text())
    assert written[hr.HALT_NEXT_ACTION_FIELD]["kind"] == "refire"
    assert "dispatch.resume_paused" not in written["resume_command"]


def _run_blitz_stage_read(ready: str, disk_adopts: bool) -> dict:
    """Run the composed `_blitz_stage_read_js` against stubbed script state; return the state after."""
    import shutil

    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    prog = (
        "const _planRel = 'docs/plans/p.md'; const _resumeLedger = false; let _stagedManifest = null;\n"
        "let _stageRefusal = null; let _diskHalt = null; let _relayGap = null; let _parked = null;\n"
        "let _parkedWaiting = null; let _parkSource = null; let _stagePending = null; let _reads = 0;\n"
        f"const _ready = {ready};\n"
        "const _adoptStageReply = async () => {};\n"
        f"const _blitzStageRead = async () => {{ _reads += 1; if ({'true' if disk_adopts else 'false'}) "
        "_stagedManifest = { rows: [] }; else _diskHalt = 'no stage manifest on disk: x'; };\n"
        "(async () => {\n"
        + ask_compose._blitz_stage_read_js("_ready", "  ")
        + "\n  console.log(JSON.stringify({ reads: _reads, staged: _stagedManifest, relayGap: _relayGap, "
        "diskHalt: _diskHalt }));\n})();\n"
    )
    out = subprocess.run(
        [node, "-"], input=prog, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_stage_reply_cut_before_its_manifest_handle_is_re_read_from_disk() -> None:
    got = _run_blitz_stage_read("{ readyOpReply: { research_belt: {} } }", disk_adopts=True)
    assert got["reads"] == 1
    assert got["staged"] == {"rows": []}
    assert got["relayGap"] is None and got["diskHalt"] is None


def test_a_cut_stage_reply_with_no_manifest_on_disk_halts_as_a_relay_gap() -> None:
    got = _run_blitz_stage_read("{ readyOpReply: { research_belt: {} } }", disk_adopts=False)
    assert got["reads"] == 1
    assert got["staged"] is None
    assert got["relayGap"] == "manifest_handle"
    assert got["diskHalt"] is None


def test_a_relay_gap_halt_without_a_sizing_stays_non_raising(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T050000-eeeeee")
    written = json.loads(
        hr.write_halt_marker(d, halted="refused", sizing_rel=None, reason=f"{hr.STAGE_RELAY_GAP_PREFIX}: x").read_text()
    )
    assert hr.HALT_NEXT_ACTION_FIELD not in written


def _xs_sizing(root: Path, tshirt: str = "XS", **over) -> None:
    import yaml

    doc = {
        "schema": "sizing-object", "name": "foo", "intent": "x", "estimate": {"tshirt": tshirt, "provisional": True},
        "route": {"XS": "dispatch", "M": "plan"}[tshirt], "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"}, "interaction_mode": "pm",
        "em_analysis": {"ask_writes": "a.py\nb.py"},
    }
    doc.update(over)
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def test_a_parked_stop_after_halt_of_an_xs_sizing_lands_sized_xs_with_the_clear_call(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZED_XS_FIELD, SIZED_XS_REASON

    _xs_sizing(tmp_path)
    d = _dir(tmp_path, "20261219T010000-aaaaaa")
    hr.write_halt_marker(d, halted="parked", sizing_rel=SIZING, reason="parked after plan: stop_after=plan")
    marker = hr.read_strict(d)
    assert marker[SIZED_XS_FIELD] is True and marker["reason"] == SIZED_XS_REASON
    assert marker["waits_on"] == {"stop_after": "plan"}
    action = marker["next_action"]
    assert action["kind"] == "refire" and action["stop_after"] == "none"
    assert '"stop_after"' not in action["call"] or '"none"' in action["call"]
    assert f'"resume_run_id": "{d.name}"' in action["call"] and '"writes": ["a.py", "b.py"]' in action["call"]
    assert "Plan landed" not in json.dumps(marker)


def test_a_given_clear_refire_envelope_is_kept_and_another_is_replaced(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import sized_xs_refire_next_action

    _xs_sizing(tmp_path)
    d = _dir(tmp_path, "20261219T010100-bbbbbb")
    mine = sized_xs_refire_next_action(run_id=d.name, sizing_rel=SIZING, writes=["z.py"])
    hr.write_halt_marker(d, halted="parked", sizing_rel=SIZING, next_action=mine)
    assert hr.read_strict(d)["next_action"]["call"] == mine["call"]
    e = _dir(tmp_path, "20261219T010200-cccccc")
    hr.write_halt_marker(e, halted="parked", sizing_rel=SIZING, next_action=mine)
    other = hr.refire_next_action_for("parked", run_id=e.name, sizing_rel=SIZING, detail="x")
    hr.write_halt_marker(e, halted="parked", sizing_rel=SIZING, next_action=other)
    assert hr.read_strict(e)["next_action"]["stop_after"] == "none"


def test_an_m_park_with_no_plan_and_a_park_with_a_plan_are_not_sized_xs(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZED_XS_FIELD

    _xs_sizing(tmp_path, "M")
    d = _dir(tmp_path, "20261219T010300-dddddd")
    hr.write_halt_marker(d, halted="parked", sizing_rel=SIZING)
    assert SIZED_XS_FIELD not in hr.read_strict(d)
    _xs_sizing(tmp_path)
    e = _dir(tmp_path, "20261219T010400-eeeeee")
    hr.write_halt_marker(e, halted="parked", sizing_rel=SIZING, plan_rel="docs/plans/p.md")
    marker = hr.read_strict(e)
    assert SIZED_XS_FIELD not in marker and "Plan landed" in json.dumps(marker["next_action"])


def test_an_intake_sizing_park_is_not_sized_xs(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZED_XS_FIELD

    _xs_sizing(tmp_path, status="draft")
    d = _dir(tmp_path, "20261219T010500-ffffff")
    hr.write_halt_marker(d, halted="parked", sizing_rel=SIZING)
    assert SIZED_XS_FIELD not in hr.read_strict(d)


def test_named_effective_stop_after_reads_none_as_the_clear(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261219T010600-aaaaab")
    d.mkdir(parents=True)
    assert hr.named_effective_stop_after(d, "none") is None
    assert hr.named_effective_stop_after(d, "plan") == "plan"


PLAN = "docs/plans/2026-10/2026-10-16-foo-abc123.md"
BLOCKING = ("R1", "R2")


def _ledger_halt(d: Path) -> None:
    hr.write_halt_marker(d, halted="ledger-check", sizing_rel=SIZING, plan_rel=PLAN, blocking=BLOCKING, blocking_items=[{"id": "R1", "remaining": "x"}])


def test_a_later_halt_after_a_halted_prior_carries_plan_blocking_and_history(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T060000-aaaaaa")
    _ledger_halt(d)
    hr.write_halt_marker(d, halted="dependents_unstarted", sizing_rel=SIZING)
    marker = hr.read_strict(d)
    assert marker["halted"] == "dependents_unstarted"
    assert marker[hr.HALT_PLAN_FIELD] == PLAN and marker[hr.HALT_BLOCKING_FIELD] == list(BLOCKING)
    assert marker[hr.HALT_BLOCKING_ITEMS_FIELD] == [{"id": "R1", "remaining": "x"}]
    assert [h["halted"] for h in marker[hr.HALT_HISTORY_FIELD]] == ["ledger-check"]


def test_a_later_halt_after_a_resumed_prior_keeps_it_in_history_and_carries_fields(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T060100-bbbbbb")
    _ledger_halt(d)
    assert hr.mark_resumed(d)
    hr.write_halt_marker(d, halted="dependents_unstarted", sizing_rel=SIZING)
    marker = hr.read_strict(d)
    assert marker["status"] == hr.STATUS_HALTED
    assert [(h["halted"], h["status"]) for h in marker[hr.HALT_HISTORY_FIELD]] == [("ledger-check", hr.STATUS_RESUMED)]
    assert marker[hr.HALT_PLAN_FIELD] == PLAN and marker[hr.HALT_BLOCKING_FIELD] == list(BLOCKING)


def test_an_explicit_empty_blocking_replaces_the_prior_one(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T060200-cccccc")
    _ledger_halt(d)
    hr.write_halt_marker(d, halted="dependents_unstarted", sizing_rel=SIZING, blocking=(), blocking_items=[])
    marker = hr.read_strict(d)
    assert marker[hr.HALT_BLOCKING_FIELD] == [] and marker[hr.HALT_BLOCKING_ITEMS_FIELD] == []
    assert marker[hr.HALT_PLAN_FIELD] == PLAN


def test_a_terminal_or_other_sizing_prior_carries_nothing(tmp_path: Path) -> None:
    d = _dir(tmp_path, "20261016T060300-dddddd")
    _ledger_halt(d)
    hr.write_halt_marker(d, halted="dependents_unstarted", sizing_rel="state/sizings/2026-10-16-other.yaml")
    other = hr.read_strict(d)
    assert hr.HALT_PLAN_FIELD not in other and hr.HALT_BLOCKING_FIELD not in other

    landed = _dir(tmp_path, "20261016T060400-eeeeee")
    _ledger_halt(landed)
    marker = hr.read_strict(landed)
    hr._write(landed, {**marker, "status": hr.STATUS_LANDED})
    hr.write_halt_marker(landed, halted="dependents_unstarted", sizing_rel=SIZING)
    again = hr.read_strict(landed)
    assert hr.HALT_PLAN_FIELD not in again and hr.HALT_BLOCKING_FIELD not in again


def test_an_accepted_abandon_resumed_prior_is_not_appended_to_history(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import abandoned_runs
    from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

    d = _dir(tmp_path, "20261016T060500-ffffff")
    hr.write_halt_marker(d, halted=abandoned_runs.HALTED_KIND, sizing_rel=SIZING, reason=ABANDON_REASON)
    assert hr.mark_resumed(d)
    hr.write_halt_marker(d, halted="dependents_unstarted", sizing_rel=SIZING)
    marker = hr.read_strict(d)
    assert not hr.payload_is_terminal(marker)
    assert not any(h.get("halted") == abandoned_runs.HALTED_KIND for h in marker.get(hr.HALT_HISTORY_FIELD, []))
