"""`op._start_requirements` never lets a same-ID launcher child mark its own run resumed while no fire is attached: the
parked halt stays `halted` and the resume request is stamped; a direct emit, a predecessor's halt and a self-resume
under a live fire still flip to `resumed`."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, op
from coordinator_core.ops.dispatch_emit.tests import _same_id_refire_fixture as fx
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.timeout(120)


@pytest.fixture
def parked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> fx.Parked:
    monkeypatch.setattr(fx.hook, "_spawn_recompose", lambda root, run_id: False)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    return fx.parked_run(tmp_path / "repo")


def _ctx(parked: fx.Parked, **over) -> dict:
    return {
        "root": parked.repo, "run_id": parked.run_id, "sizing_rel": parked.sizing_rel, "rebound": False,
        "reserved_parent": None, "resumes_ask": None, "resumed_from": None, "stop_after": None,
        "chain_parent": None, "prompt": None, "inherited_base": None, "launcher_child": False, **over,
    }


def test_a_same_id_launcher_child_with_no_fire_leaves_the_marker_halted_and_stamps_the_request(parked):
    op._start_requirements(_ctx(parked, rebound=True, launcher_child=True), all_of_pm_ask=False)
    assert fx.marker(parked)["status"] == "halted" and fx.marker(parked)["halted"] == "parked"
    assert (parked.rd / halted_run.RESUME_REQUESTED_FILE).is_file()


def test_the_fixture_refire_leaves_the_marker_halted(parked):
    fx.same_id_refire(parked.repo, parked.run_id)
    assert fx.marker(parked)["status"] == "halted"


def test_the_stamped_halt_flips_once_a_fire_started_after_the_stamp_is_live(parked, monkeypatch):
    op._start_requirements(_ctx(parked, rebound=True, launcher_child=True), all_of_pm_ask=False)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: since is not None)
    assert halted_run.supersede_if_resume_fire_live(parked.repo, parked.run_id) is True
    assert fx.marker(parked)["status"] == "resumed"


def test_a_direct_emit_of_the_same_id_still_marks_resumed(parked):
    op._start_requirements(_ctx(parked, rebound=True), all_of_pm_ask=False)
    assert fx.marker(parked)["status"] == "resumed"


def test_a_launcher_child_self_resume_under_a_live_fire_still_marks_resumed(parked, monkeypatch):
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    op._start_requirements(_ctx(parked, rebound=True, launcher_child=True), all_of_pm_ask=False)
    assert fx.marker(parked)["status"] == "resumed"


def test_a_successor_launcher_child_still_marks_its_predecessor_resumed(parked):
    successor = "warp-2026-12-17-samid-20261217T010000-aaaaaa"
    ctx = _ctx(parked, run_id=successor, resumes_ask=parked.run_id, launcher_child=True)
    op._start_requirements(ctx, all_of_pm_ask=False)
    assert fx.marker(parked)["status"] == "resumed"


def test_a_run_with_no_halt_marker_stays_non_raising(parked):
    (parked.rd / halted_run.HALTED_FILE).unlink()
    assert op._resume_halt_marker(parked.repo, parked.run_id, parked.run_id, launched=True) is False
