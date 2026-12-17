"""A run manifest with no rows and no review_declared_paths still stamps every path the run would land."""
from __future__ import annotations

import json

from coordinator_core.git import commit
from coordinator_core.ops import dispatch_test_leg as dtl
from coordinator_core.ops.dispatch_emit import ask_contract, run_write_set

RUN = "ask-test-d82b64"
TEST = "tests/test_mod.py"
PRODUCT = "pkg/mod.py"


def test_green_leg_stamps_the_product_path_beside_the_test_target(tmp_path, monkeypatch):
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True)
    manifest = run_dir / "manifest.json"
    manifest.write_text(json.dumps({"rows": [], "review_declared_paths": [], "test_targets": [TEST]}), encoding="utf-8")
    monkeypatch.setattr(ask_contract, "record_dir", lambda root, run_id: run_dir)
    monkeypatch.setattr(run_write_set, "run_write_set_full", lambda root, run_id, session, peer_held=True: ((PRODUCT, TEST), {}))
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda root, rel: f"blob-{rel}")
    result = {"status_after": "pass", "status": "pass", "failing": [], "tests_run": 3, "tests_failed": 0, "pytest_exit_code": 0}
    out = dtl._record_matched_head_leg(manifest, result, tmp_path, [TEST])["result"]
    assert set(out["tested_blobs"]) == {TEST, PRODUCT}
    assert out["tested_targets"] == [TEST]
