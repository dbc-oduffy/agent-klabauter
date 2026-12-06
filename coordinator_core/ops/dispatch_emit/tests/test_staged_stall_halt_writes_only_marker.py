"""A staged-stall halt writes halted.json only: no run-stage stamp, no resume build, no prompt re-render."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir, write_run_stage_at

BOUND = staged_stall.STAGED_STALL_BOUND_SECS


@pytest.fixture(autouse=True)
def _index(monkeypatch: pytest.MonkeyPatch):
    runs: set[str] = set()
    monkeypatch.setattr(staged_stall.live_run_index, "read", lambda root, ms, **kw: {r: frozenset() for r in runs})
    monkeypatch.setattr(staged_stall, "_notify", lambda target, text: "handed-off")
    return runs


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: calls.append((root, run_id)))
    return calls


def _stale_run(repo: Path, index: set, run_id: str) -> Path:
    rdir = record_dir(repo, run_id)
    (rdir / "prompts").mkdir(parents=True, exist_ok=True)
    (rdir / "prompts" / "row-prompt.md").write_text("old template text\n", encoding="utf-8")
    write_run_stage_at(rdir, "staged", session_id="sess-A")
    old = time.time() - (BOUND + 300)
    for path in [rdir, *rdir.rglob("*")]:
        os.utime(path, (old, old))
    index.add(run_id)
    return rdir


def _snapshot(rdir: Path) -> dict:
    return {str(p.relative_to(rdir)): p.read_bytes() for p in sorted(rdir.rglob("*")) if p.is_file()}


def test_staged_stall_halt_leaves_every_other_file_byte_identical(tmp_path, _index, spawned) -> None:
    rdir = _stale_run(tmp_path, _index, "warp-2026-11-05-stale-aaaaaa-20261105T193635-85710d")
    before = _snapshot(rdir)
    assert staged_stall.on_idle_tick([tmp_path], time.time()) is True
    after = _snapshot(rdir)
    assert set(after) - set(before) == {halted_run.HALTED_FILE}
    assert {k: v for k, v in after.items() if k in before} == before
    assert json.loads(after[halted_run.HALTED_FILE])["halted"] == staged_stall.HALT_STAGED_STALL
    assert spawned == []
    assert read_run_stage(tmp_path, rdir.name)["stage"] == "staged"


def test_other_halt_kinds_still_stamp_the_stage_and_schedule_the_resume_build(tmp_path, spawned) -> None:
    rdir = record_dir(tmp_path, "warp-2026-11-05-other-bbbbbb-20261105T193635-85710d")
    rdir.mkdir(parents=True)
    write_run_stage_at(rdir, "staged", session_id="sess-A")
    halted_run.write_halt_marker(rdir, halted="abandoned", sizing_rel="docs/sizing.md", reason="r")
    assert read_run_stage(tmp_path, rdir.name)["stage"] == "halted"
    assert [run_id for _, run_id in spawned] == [rdir.name]
