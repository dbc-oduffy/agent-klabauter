"""live_predecessor_run joins a predecessor plan's sizing_object to its live or parked run."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import predecessor_run, run_token, stage_wait

pytestmark = pytest.mark.complete

SCRIPT = "scratch/warp/run.workflow.mjs"
SIZING = "state/sizings/pred.yaml"
PLAN = "docs/plans/2026-12/pred.md"


def _rid(tag: str = "abcdef") -> str:
    return f"warp-s-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 60))}-{tag}"


def _repo(tmp_path: Path, sizing_object: str | None = SIZING) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans" / "2026-12").mkdir(parents=True)
    fm = f"sizing_object: {sizing_object}\n" if sizing_object is not None else ""
    (tmp_path / PLAN).write_text(f"---\nstatus: executing\n{fm}---\n\n# p\n", encoding="utf-8")
    return tmp_path


def _mark_halted(root: Path, run_id: str) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    path = rec / "halted.json"
    path.write_text(json.dumps({"status": "halted", "sizing_rel": SIZING}), encoding="utf-8")
    future = time.time() + 5
    os.utime(path, (future, future))


def test_a_live_run_bound_to_the_predecessor_sizing_is_returned(tmp_path):
    root = _repo(tmp_path)
    run_id = _rid()
    run_token.mint(root, run_id, SCRIPT, session_id="s1", sizing_rel=SIZING)
    assert predecessor_run.live_predecessor_run(root, PLAN) == run_id


def test_a_run_bound_to_another_sizing_is_not_returned(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, _rid(), SCRIPT, session_id="s1", sizing_rel="state/sizings/other.yaml")
    assert predecessor_run.live_predecessor_run(root, PLAN) is None


def test_an_unbound_raw_ask_never_matches(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, _rid(), SCRIPT, session_id="s1", sizing_rel=None)
    assert predecessor_run.live_predecessor_run(root, PLAN) is None


def test_an_absolute_sizing_spelling_names_the_same_sizing(tmp_path):
    root = _repo(tmp_path)
    run_id = _rid()
    run_token.mint(root, run_id, SCRIPT, session_id="s1", sizing_rel=str(root / SIZING))
    assert predecessor_run.live_predecessor_run(root, PLAN) == run_id


def test_a_halted_run_with_no_park_is_not_returned(tmp_path):
    root = _repo(tmp_path)
    run_id = _rid()
    run_token.mint(root, run_id, SCRIPT, session_id="s1", sizing_rel=SIZING)
    _mark_halted(root, run_id)
    assert predecessor_run.live_predecessor_run(root, PLAN) is None


def test_a_parked_run_whose_token_is_not_live_is_returned(tmp_path):
    root = _repo(tmp_path)
    run_id = _rid()
    stage_wait.park(root, run_id, ["warp-s-20260101T000000-fedcba"], [], sizing_rel=SIZING)
    assert stage_wait.read(root, run_id) is not None
    assert not run_token.is_live(root, run_id)
    held = [{"run_id": run_id, "sizing_rel": SIZING}]
    assert predecessor_run.live_predecessor_run(root, PLAN, held) == run_id


def test_a_held_record_with_neither_live_token_nor_park_is_not_returned(tmp_path):
    root = _repo(tmp_path)
    held = [{"run_id": _rid(), "sizing_rel": SIZING}]
    assert predecessor_run.live_predecessor_run(root, PLAN, held) is None


def test_passed_held_records_are_used_without_a_fresh_listing(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    run_token.mint(root, _rid(), SCRIPT, session_id="s1", sizing_rel=SIZING)

    def _boom(_root):
        raise AssertionError("held_records must not be re-read")

    monkeypatch.setattr(run_token, "held_records", _boom)
    assert predecessor_run.live_predecessor_run(root, PLAN, []) is None


@pytest.mark.parametrize("sizing_object", [None, "null"])
def test_a_plan_with_no_sizing_object_resolves_to_none(tmp_path, sizing_object):
    root = _repo(tmp_path, sizing_object)
    run_token.mint(root, _rid(), SCRIPT, session_id="s1", sizing_rel=SIZING)
    assert predecessor_run.live_predecessor_run(root, PLAN) is None


def test_a_missing_or_escaping_plan_resolves_to_none(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, _rid(), SCRIPT, session_id="s1", sizing_rel=SIZING)
    assert predecessor_run.live_predecessor_run(root, "docs/plans/absent.md") is None
    assert predecessor_run.live_predecessor_run(root, "../outside.md") is None
