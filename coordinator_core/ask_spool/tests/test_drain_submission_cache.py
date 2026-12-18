"""The drain's run-dir scan reuses a parsed submission until its dir changes or the drain rewrites it in place."""
from __future__ import annotations

import json

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT


def _sub(root, run_id, data):
    d = root / RUN_DIR_ROOT / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "submission.json").write_text(json.dumps(data), encoding="utf-8")
    return d


def test_an_in_place_stamp_is_seen_by_the_next_scan(tmp_path):
    _sub(tmp_path, "ask-20261218T000000-aaaaaa", {"session_id": "s"})
    assert dict(drain._submissions(tmp_path, 0))["ask-20261218T000000-aaaaaa"].get("spool_id") is None
    drain._stamp(tmp_path, "ask-20261218T000000-aaaaaa", "sp1")
    assert dict(drain._submissions(tmp_path, 0))["ask-20261218T000000-aaaaaa"]["spool_id"] == "sp1"


def test_a_dir_without_a_submission_is_skipped_and_found_once_written(tmp_path, monkeypatch):
    monkeypatch.setattr(drain, "_NO_SUBMISSION_TTL_S", 0.0)
    d = tmp_path / RUN_DIR_ROOT / "ask-20261218T000000-bbbbbb"
    d.mkdir(parents=True)
    assert "ask-20261218T000000-bbbbbb" not in dict(drain._submissions(tmp_path, 0))
    _sub(tmp_path, "ask-20261218T000000-bbbbbb", {"spool_id": "sp2"})
    assert dict(drain._submissions(tmp_path, 0))["ask-20261218T000000-bbbbbb"]["spool_id"] == "sp2"
