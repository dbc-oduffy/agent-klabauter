"""A halt-time re-mint keeps the launcher's token redeemable for the same run, never another run's or a spent one."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run, run_token

pytestmark = pytest.mark.complete

SCRIPT = "scratch/warp/run.workflow.mjs"
RESUME = "scratch/warp/run.resume.mjs"
SIZING = "state/sizings/s.yaml"


def _rid(tag: str) -> str:
    return f"warp-s-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 60))}-{tag}"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / SIZING).write_text("status: open\n", encoding="utf-8")
    return tmp_path


def _halt(root: Path, run_id: str) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    marker = rec / "halted.json"
    marker.write_text(json.dumps({"status": "halted", "sizing_rel": SIZING}), encoding="utf-8")
    future = time.time() + 5
    os.utime(marker, (future, future))


def _halted_and_reminted(root: Path, run_id: str, monkeypatch) -> str:
    launcher = run_token.mint(root, run_id, SCRIPT, session_id="s1", sizing_rel=SIZING)
    _halt(root, run_id)
    later = time.time() + 10
    monkeypatch.setattr(time, "time", lambda: later)
    run_token.bind_resume_token(root, run_id, RESUME, session_id="s1", sizing_rel=SIZING)
    return launcher


def test_launcher_token_is_redeemed_after_a_halt_time_remint(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    run_id = _rid("aaaaaa")
    launcher = _halted_and_reminted(root, run_id, monkeypatch)

    assert land_run._redeem_or_answer(root, run_id, launcher, SCRIPT) is None


def test_another_runs_token_is_still_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    run_id, other = _rid("aaaaaa"), _rid("bbbbbb")
    _halted_and_reminted(root, run_id, monkeypatch)
    foreign = run_token.mint(root, other, SCRIPT, session_id="s2", sizing_rel=SIZING)

    out = land_run._redeem_or_answer(root, run_id, foreign, SCRIPT)

    assert out is not None and out.get("refused") == "run-token"


def test_a_spent_launcher_token_is_still_refused(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    run_id = _rid("aaaaaa")
    launcher = _halted_and_reminted(root, run_id, monkeypatch)
    assert land_run._redeem_or_answer(root, run_id, launcher, SCRIPT) is None
    run_token.consume(root, run_id, landed={"sha": "0" * 40, "rows": ["C1"], "paths": ["p.py"]})

    out = land_run._redeem_or_answer(root, run_id, launcher, SCRIPT)

    assert out is not None
    assert not run_token.admits(root, run_id, launcher, SCRIPT)
