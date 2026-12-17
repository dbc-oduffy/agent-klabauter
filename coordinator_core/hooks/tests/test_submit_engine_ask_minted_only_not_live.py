"""A sizing whose only run sat at stage `minted` past the grace, with a recorded submission but no launcher and no
emit holder, is not "already working": the hook answers the stranded start envelope naming the run and the
`dispatch.minted_run` start. A minted-only run still inside the grace, or one a live emit holds, stays live."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _hso, _payload, _repo
from coordinator_core.ops.dispatch_emit import minted_run, run_token

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-12/2026-12-09-bf1f4a-2-minted-only.yaml"
SESSION = "b7c4697f-945a-4fff-9d5c-ee4f41cc945a"
RUN_ID = "ask-20261209T200544-86a892"


def _mint(root: Path, age: float, *, with_submission: bool = True, with_dir: bool = True) -> Path:
    run_token.mint(root, RUN_ID, f"scratch/warp/{RUN_ID}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING)
    path = run_token._record_path(root, RUN_ID)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - age
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    rd = root / "state" / "warp" / RUN_ID
    if with_dir:
        rd.mkdir(parents=True)
        (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
        if with_submission:
            transcript = root / "transcript.jsonl"
            transcript.write_text("{}\n", encoding="utf-8")
            sub = warp_live._submission_path(root, RUN_ID)
            sub.parent.mkdir(parents=True, exist_ok=True)
            sub.write_text(
                json.dumps({
                    "session_id": SESSION, "script_path": f"scratch/warp/{RUN_ID}.workflow.mjs",
                    "tool_use_id": "toolu_01minted", "transcript_path": str(transcript),
                }),
                encoding="utf-8",
            )
    return rd


def test_a_minted_only_run_past_the_grace_with_no_launcher_is_stranded_not_already_working(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _mint(root, warp_live.MINTED_RUNNER_GRACE_SECONDS + 600)
    emit = _Emit()

    out = mod.evaluate(_payload(root, {"sizing": SIZING}), emit=emit)

    text = json.dumps(out)
    assert "is already working" not in text, text
    assert emit.calls == []
    assert RUN_ID in text
    assert minted_run.OP_NAME in text


def test_a_run_the_harness_reads_live_but_that_never_left_minted_is_stranded_past_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _mint(root, warp_live.MINTED_RUNNER_GRACE_SECONDS + 600)
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda *_a, **_k: RUN_ID)
    emit = _Emit()

    out = mod.evaluate(_payload(root, {"sizing": SIZING}), emit=emit)

    text = json.dumps(out)
    assert "is already working" not in text, text
    assert emit.calls == []
    assert RUN_ID in text and minted_run.OP_NAME in text


def test_a_minted_only_run_inside_the_grace_is_still_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _mint(root, 5)
    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda *_a, **_k: RUN_ID)

    out = mod.evaluate(_payload(root, {"sizing": SIZING}), emit=_Emit())

    assert "is already working" in json.dumps(out)


def test_a_minted_only_run_a_live_emit_holds_is_not_stranded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _mint(root, warp_live.MINTED_RUNNER_GRACE_SECONDS + 600)
    monkeypatch.setattr(minted_run, "emit_live", lambda _root, run_id: run_id == RUN_ID)

    assert warp_live.minted_only_stranded(root, RUN_ID) is False
    out = mod.evaluate(_payload(root, {"sizing": SIZING}), emit=_Emit())
    assert minted_run.OP_NAME not in json.dumps(out) or RUN_ID not in json.dumps(out)


def test_a_run_past_minted_is_never_stranded_by_the_predicate(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rd = _mint(root, warp_live.MINTED_RUNNER_GRACE_SECONDS + 600)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "staged", "staged_at": "2026-12-09T20:07:00Z"}), encoding="utf-8")

    assert warp_live.minted_only_stranded(root, RUN_ID) is False
