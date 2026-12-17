"""A halt resumed on the Workflow tool (no headless fire record) reads resumed once its stage stamps after the resume request."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261217T173757-d1b94a"


def _setup(root: Path, stage: str, activity_offset: float) -> Path:
    (root / ".git").mkdir()
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True)
    halted_run.write_halt_marker(rd, halted="gate-reply-invalid", sizing_rel="state/sizings/x.yaml")
    stamp = time.time()
    (rd / halted_run.RESUME_REQUESTED_FILE).write_text(repr(stamp), encoding="ascii")
    at = datetime.fromtimestamp(stamp + activity_offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage, "last_activity_at": at}), encoding="utf-8")
    return rd


def _status(rd: Path) -> str:
    return json.loads((rd / "halted.json").read_text(encoding="utf-8"))["status"]


def test_stage_stamped_after_request_supersedes_halt(tmp_path: Path) -> None:
    rd = _setup(tmp_path, "minted", 60)
    assert halted_run.supersede_if_resume_fire_live(tmp_path, RUN) is True
    assert _status(rd) == "resumed"


def test_stage_stamped_before_request_or_halted_stays_halted(tmp_path: Path) -> None:
    rd = _setup(tmp_path, "minted", -3600)
    assert halted_run.supersede_if_resume_fire_live(tmp_path, RUN) is False
    (rd / "run-stage.json").write_text(
        json.dumps({"stage": "halted", "last_activity_at": "2999-01-01T00:00:00Z"}), encoding="utf-8")
    assert halted_run.supersede_if_resume_fire_live(tmp_path, RUN) is False
    assert _status(rd) == "halted"
