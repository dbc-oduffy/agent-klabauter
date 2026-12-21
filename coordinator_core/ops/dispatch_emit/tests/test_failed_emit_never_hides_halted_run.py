"""A refire whose emit failed leaves a work-free `run_failed` halt; the next refire still resumes the older run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

SIZING = "state/sizings/2026-10-16-failed-emit.yaml"
WARP = "warp-2026-10-16-failed-emit-{}"
OLD = WARP.format("20261020T010101-aaaaaa")
FAILED = WARP.format("20261021T010101-bbbbbb")
ASK = "ask-20261020T020202-cccccc"


def _run(root: Path, run_id: str, *, halted: str, **files) -> Path:
    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True)
    hr.write_halt_marker(rd, halted=halted, sizing_rel=SIZING)
    for name, value in files.items():
        (rd / name.replace("_", ".")).write_text(json.dumps(value), encoding="utf-8")
    return rd


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / SIZING).parent.mkdir(parents=True)
    (tmp_path / SIZING).write_text("schema: sizing-object\n", encoding="utf-8")
    monkeypatch.setattr(hr, "_RESUME_SPAWNER", lambda r, run_id: None)
    return tmp_path


def test_the_older_halted_run_is_resumed_past_a_failed_emit(root: Path) -> None:
    _run(root, OLD, halted="criterion", run_json={"run_id": OLD})
    _run(root, FAILED, halted="run_failed")
    assert hr.halted_run_for(root, SIZING) == OLD


def test_a_halted_ask_run_is_resumed_past_a_failed_emit(root: Path) -> None:
    _run(root, ASK, halted="criterion", run_json={"run_id": ASK})
    _run(root, FAILED, halted="run_failed")
    assert hr._halted_asks(root, SIZING) == [ASK]


def test_a_failed_emit_alone_is_still_the_run_a_refire_resumes(root: Path) -> None:
    _run(root, FAILED, halted="run_failed")
    assert hr.halted_run_for(root, SIZING) == FAILED


def test_a_failed_emit_over_a_landed_run_is_still_returned(root: Path) -> None:
    rd = _run(root, OLD, halted="criterion", run_json={"run_id": OLD})
    assert hr.mark_closed(rd, "test", "2026-10-20T02:00:00Z")
    _run(root, FAILED, halted="run_failed")
    assert hr.halted_run_for(root, SIZING) == FAILED


@pytest.mark.parametrize("owned", [{"run_json": {}}, {"held_json": {}}, {"notes_jsonl": {"at": "2026-10-21T02:00:00Z"}}])
def test_a_started_held_or_noted_failed_run_still_wins(root: Path, owned: dict) -> None:
    _run(root, OLD, halted="criterion", run_json={"run_id": OLD})
    _run(root, FAILED, halted="run_failed", **owned)
    assert hr.halted_run_for(root, SIZING) == FAILED
