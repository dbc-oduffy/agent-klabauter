"""A built ``close`` block carries ``validation``: _close_block and dispatch.land_run at default arguments."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.ops.ceremony import close_background
from coordinator_core.ops.dispatch_emit import land_run, run_close
from coordinator_core.ops.dispatch_emit.run_end_validation import KEYS, NOT_HELD
from coordinator_core.ops.dispatch_emit.terminal_commit_closeout import _close_block

SIZING = "intent: Ship the widget.\nexit_criterion:\n  statement: The widget renders.\n"


def _ctx(tmp_path: Path) -> dict:
    return {
        "legs": {"lessons": run_close.LegResult("ran", "lessons filed")},
        "applies": True,
        "presets": {},
        "kind": "plan-run",
        "root": tmp_path,
        "plan_rel": "docs/plans/x.md",
        "run_id": "r1",
        "completion_entry": None,
    }


def test_close_block_carries_validation_with_ran_and_not_checked_apart(tmp_path: Path) -> None:
    block = _close_block(_ctx(tmp_path), {"committed": False})
    val = block["validation"]
    assert tuple(val) == KEYS
    assert val["stated_task"] == NOT_HELD
    assert any(item.startswith("lessons") for item in val["ran"])
    unchecked = " ".join(val["not_checked"])
    assert "review [failed]" in unchecked
    assert re.search(r"\+\d+ more$", unchecked)
    assert not any(item.startswith("review") for item in val["ran"])


def test_queued_leg_is_not_checked_never_run() -> None:
    block = {
        "legs": {
            "review": {"status": "queued", "detail": "queued by the review-stamp leg"},
            "lessons": {"status": "discharged", "detail": ""},
            "post-close": {"status": "not-applicable", "detail": "run does not land code"},
            "session-shape": {"status": "session-bound", "detail": ""},
        },
        "open_parts": ["row C9"],
        "missing_receipts": ["stage-a"],
    }
    val = run_close.with_validation(block, SIZING)["validation"]
    assert val["stated_task"] == "Ship the widget."
    assert val["exit_criterion"].startswith("The widget renders.")
    assert val["ran"] == ["lessons"]
    assert val["not_checked"][:2] == ["open part: row C9", "missing receipt: stage-a"]
    assert "review [queued]: queued by the review-stamp leg" in val["not_checked"]
    assert "session-shape [session-bound]" in val["not_checked"]
    assert "post-close [not-applicable]: run does not land code" in val["not_checked"]


def test_land_run_default_close_carries_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import claims

    repo, script = driver.build_fixture(tmp_path / "work")
    outbox = tmp_path / "lessons-outbox"
    outbox.mkdir()
    monkeypatch.setenv("LESSON_PROMOTE_OUTBOX_ROOT", str(outbox))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(close_background, "_launch_close_review", lambda ctx: True)
    monkeypatch.setattr(
        claims, "list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([("handoff-claims", "b.md")], [])
    )
    out = land_run._handler(
        {"script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
         "inline_review": copy.deepcopy(driver.INLINE_REVIEW)},
        repo_root=repo / ".git",
    )
    assert out.get("committed") is True, out
    val = out["close"]["validation"]
    assert tuple(val) == KEYS
    assert "review [queued]: queued by the review-stamp leg" in val["not_checked"]
    assert not any(item.startswith("review") for item in val["ran"])
