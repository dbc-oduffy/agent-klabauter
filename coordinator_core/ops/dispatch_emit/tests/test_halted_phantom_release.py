"""A phantom `resumed` marker (resumed, never launched) is restored to `halted` with its sizing; a launched run is left."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SIZING = "state/sizings/2026-12-15-phantom.yaml"
RUN = "warp-2026-12-15-phantom-20261215T100000-aaaaaa"
CHILD = "warp-2026-12-15-phantom-20261215T110000-bbbbbb"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    return tmp_path


def _stage(root: Path, run_id: str, stage: str, age_s: float = 0.0) -> None:
    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    path = rd / "run-stage.json"
    path.write_text(json.dumps({"stage": stage}), encoding="utf-8")
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))


def _phantom(root: Path, *, sizing_rel: str | None = SIZING) -> Path:
    """RUN halted `minted_without_dispatch`, then flipped `resumed`; the stage reads `minted`, no fire."""
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(rd, halted="minted_without_dispatch", sizing_rel=sizing_rel or SIZING)
    assert halted_run.mark_resumed(rd)
    if sizing_rel is None:
        marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
        marker.pop("sizing_rel")
        (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
        (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
        (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
        (root / SIZING).write_text("schema: sizing-object\n", encoding="utf-8")  # a recovered sizing must be on disk
    _stage(root, RUN, "minted")
    return rd


def _status(rd: Path) -> str:
    return json.loads((rd / "halted.json").read_text(encoding="utf-8"))["status"]


def test_a_phantom_resumed_marker_is_restored_to_halted_naming_its_sizing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _phantom(repo)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)
    (rd / "requirements.md").write_bytes(b"# requirements\nR1 kept\n")
    before = (rd / "requirements.md").read_bytes()
    assert halted_run.reconcile_phantom_resumed(rd, repo) is True
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["sizing_rel"] == SIZING
    assert (rd / "requirements.md").read_bytes() == before


def test_the_sizing_is_recovered_from_the_run_record_when_the_marker_lost_it(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _phantom(repo, sizing_rel=None)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is True
    assert json.loads((rd / "halted.json").read_text(encoding="utf-8"))["sizing_rel"] == SIZING


def test_a_run_with_a_runner_stays_resumed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _phantom(repo)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: False)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is False
    assert _status(rd) == "resumed"
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: True)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is False
    assert _status(rd) == "resumed"


def test_a_halted_marker_is_not_touched(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    halted_run.write_halt_marker(rd, halted="minted_without_dispatch", sizing_rel=SIZING)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is False


def _staged_predecessor(repo: Path) -> tuple[Path, bytes]:
    """RUN resumed after real work (stage `halted`, a staged product), CHILD its successor."""
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=SIZING)
    (rd / "report.json").write_bytes(b'{"staged": "product"}')
    assert halted_run.mark_resumed(rd)
    _stage(repo, RUN, "halted")
    child = record_dir(repo, CHILD)
    child.mkdir(parents=True)
    (child / "run.json").write_text(json.dumps({"sizing_rel": SIZING, rl.RESUMED_FROM_FIELD: RUN}), encoding="utf-8")
    return rd, (rd / "report.json").read_bytes()


def test_a_successor_that_never_launched_leaves_the_predecessor_halted_with_its_product(repo: Path) -> None:
    rd, product = _staged_predecessor(repo)
    _stage(repo, CHILD, "minted", age_s=warp_live.MINTED_RUNNER_GRACE_SECONDS + 60)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is True
    assert _status(rd) == "halted"
    assert (rd / "report.json").read_bytes() == product
    assert record_dir(repo, CHILD).is_dir()


def test_a_successor_inside_its_grace_or_past_minted_keeps_the_predecessor_resumed(repo: Path) -> None:
    rd, _ = _staged_predecessor(repo)
    _stage(repo, CHILD, "minted", age_s=5)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is False
    _stage(repo, CHILD, "staged", age_s=warp_live.MINTED_RUNNER_GRACE_SECONDS + 60)
    assert halted_run.reconcile_phantom_resumed(rd, repo) is False
    assert _status(rd) == "resumed"


# --- phantom_holders: a dead owner releases, hunks or not. ---

_HOLDER = "ask-20261024T000000-aaaaaa"
_HOLDER_PATH = "src/target.py"


def _patch_owners(monkeypatch: pytest.MonkeyPatch, owners: dict, live: set) -> None:
    from coordinator_core.session import liveness

    monkeypatch.setattr(halted_run, "recorded_emitter", lambda root, rid: owners.get(rid))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid in live)


def test_dead_owner_is_phantom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_phantom_release as hpr

    _patch_owners(monkeypatch, {_HOLDER: "s1"}, set())
    assert hpr.phantom_holders(tmp_path, [_HOLDER], {_HOLDER: {_HOLDER_PATH}}) == {_HOLDER}


def test_live_owner_is_not_phantom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_phantom_release as hpr

    _patch_owners(monkeypatch, {_HOLDER: "s1"}, {"s1"})
    assert hpr.phantom_holders(tmp_path, [_HOLDER], {_HOLDER: {_HOLDER_PATH}}) == set()


def test_unknown_owner_is_not_phantom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_phantom_release as hpr

    _patch_owners(monkeypatch, {}, set())
    assert hpr.phantom_holders(tmp_path, [_HOLDER], {_HOLDER: {_HOLDER_PATH}}) == set()


def test_empty_withheld_is_not_phantom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_phantom_release as hpr

    _patch_owners(monkeypatch, {_HOLDER: "s1"}, set())
    assert hpr.phantom_holders(tmp_path, [_HOLDER], {_HOLDER: set()}) == set()


def test_reader_exception_returns_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_phantom_release as hpr

    def boom(root, rid):
        raise RuntimeError("receipt unreadable")

    monkeypatch.setattr(halted_run, "recorded_emitter", boom)
    assert hpr.phantom_holders(tmp_path, [_HOLDER], {_HOLDER: {_HOLDER_PATH}}) == set()
