import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halt_pauses
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261210T000000-abc123"


def _stage(base: Path, **fields) -> None:
    rd = record_dir(base, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "halted", "phase": "executing", **fields}), encoding="utf-8")


def test_a_heartbeat_restamp_between_reads_is_no_identity_change(tmp_path: Path) -> None:
    _stage(tmp_path, last_activity_at="2026-12-10T12:00:00Z")
    before = halt_pauses._stage_identity(tmp_path, RUN)
    _stage(tmp_path, last_activity_at="2026-12-10T12:00:09Z")
    after = halt_pauses._stage_identity(tmp_path, RUN)
    assert halt_pauses._identity_changes(before, after) == []


def test_a_stage_change_between_reads_is_still_an_identity_change(tmp_path: Path) -> None:
    _stage(tmp_path, last_activity_at="2026-12-10T12:00:00Z")
    before = halt_pauses._stage_identity(tmp_path, RUN)
    _stage(tmp_path, last_activity_at="2026-12-10T12:00:00Z", phase="committing")
    after = halt_pauses._stage_identity(tmp_path, RUN)
    assert halt_pauses._identity_changes(before, after) == ["run_stage_sha256"]
