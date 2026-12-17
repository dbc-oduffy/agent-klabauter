"""`prelaunch_out`: emit_script fills the out-dict `_dispatch_emit_body` passes, so dispatch.emit surfaces a parked prelaunch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.dispatch_emit.emit import emit_script
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

from .conftest import REVIEW_KW
from .test_hold_rows import _plan


@pytest.fixture
def plan(tmp_path: Path) -> Path:
    path = tmp_path / "p.md"
    path.write_text(_plan([("C1", None), ("C8", None), ("C9", "C8")]), encoding="utf-8")
    return path


def test_emit_script_fills_prelaunch_out_with_the_rows_that_dispatch(plan, tmp_path: Path) -> None:
    out: dict = {}

    emit_script(plan, repo_root=tmp_path, prelaunch_out=out, **REVIEW_KW)

    assert out == {"run": ["C1", "C8", "C9"], "parked": []}


def test_held_rows_leave_the_run_list(plan, tmp_path: Path) -> None:
    out: dict = {}

    emit_script(
        plan, repo_root=tmp_path, hold_rows=frozenset({"C8"}), hold_reason="r",
        prelaunch_out=out, **REVIEW_KW,
    )

    assert out == {"run": ["C1"], "parked": []}


def test_dispatch_emit_runs_through_emit_script_and_surfaces_nothing_when_nothing_parks(
    plan, tmp_path: Path
) -> None:
    target = tmp_path / "x.mjs"

    reply = _dispatch_emit({"plan_path": str(plan), "output_path": str(target), "session_id": "s1"})

    assert target.is_file()
    assert "prelaunch" not in reply
    assert "prelaunch" not in json.loads((tmp_path / "x.mjs.emitted.json").read_text(encoding="utf-8"))


def test_dispatch_emit_surfaces_a_parked_prelaunch_in_reply_and_receipt(
    plan, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = emit_op.emit_script

    def parking(*args, prelaunch_out=None, **kwargs):
        text = real(*args, prelaunch_out=prelaunch_out, **kwargs)
        prelaunch_out["parked"] = [{"row": "C9", "reason": "waits on C8"}]
        return text

    monkeypatch.setattr(emit_op, "emit_script", parking)
    target = tmp_path / "y.mjs"

    reply = _dispatch_emit({"plan_path": str(plan), "output_path": str(target), "session_id": "s1"})

    expected = {"run": ["C1", "C8", "C9"], "parked": [{"row": "C9", "reason": "waits on C8"}]}
    assert reply["prelaunch"] == expected
    receipt = json.loads((tmp_path / "y.mjs.emitted.json").read_text(encoding="utf-8"))
    assert receipt["prelaunch"] == expected
