"""red_at_head: a blocker is credited only when every named node id is red at HEAD by a recorded source."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import baseline_reds, clean_overlay_verify
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.preexisting_blocker import blocker_ids, red_at_head

RUN = "run-abc"
ID = "pkg/tests/test_x.py::test_a"
OTHER = "pkg/tests/test_y.py::test_b"


def _manifest(root, ids):
    (root / baseline_reds.MANIFEST_NAME).write_text(json.dumps({"test_ids": ids, "errors": []}), encoding="utf-8")


def _verdict(root, verdict, failing):
    path = clean_overlay_verify.verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"verdict": verdict, "failing_ids": failing}), encoding="utf-8")


def _ruling(root, node_id):
    d = rl.run_dir(root, RUN)
    d.mkdir(parents=True, exist_ok=True)
    (d / "pre_existing_ruled.jsonl").write_text(json.dumps({"nodeid": node_id, "reason": "red at HEAD"}) + "\n", encoding="utf-8")


def test_manifest_source_alone(tmp_path):
    _manifest(tmp_path, [ID])
    assert red_at_head(tmp_path, RUN, f" {ID} fails") == f"pre-existing red: {ID}"


def test_overlay_verdict_source_alone_without_manifest(tmp_path):
    _verdict(tmp_path, "pre_existing", [ID])
    assert not (tmp_path / baseline_reds.MANIFEST_NAME).exists()
    assert red_at_head(tmp_path, RUN, ID) == f"pre-existing red: {ID}"


def test_overlay_verdict_not_pre_existing_contributes_nothing(tmp_path):
    _verdict(tmp_path, "red", [ID])
    assert red_at_head(tmp_path, RUN, ID) is None


def test_em_ruling_source_alone(tmp_path):
    _ruling(tmp_path, ID)
    assert red_at_head(tmp_path, RUN, ID) == f"pre-existing red: {ID}"


def test_one_id_not_red_refuses(tmp_path):
    _manifest(tmp_path, [ID])
    assert red_at_head(tmp_path, RUN, f"{ID} and {OTHER}") is None


def test_ids_may_come_from_different_sources(tmp_path):
    _manifest(tmp_path, [ID])
    _ruling(tmp_path, OTHER)
    assert red_at_head(tmp_path, RUN, f"{ID}, {OTHER}") == f"pre-existing red: {ID}, {OTHER}"


def test_no_node_id_is_never_credited(tmp_path):
    _manifest(tmp_path, [ID])
    assert red_at_head(tmp_path, RUN, "the build is red; see pkg/tests/test_x.py") is None
    assert red_at_head(tmp_path, RUN, "") is None


def test_no_sources_refuses(tmp_path):
    assert red_at_head(tmp_path, RUN, ID) is None
    assert red_at_head(tmp_path, None, ID) is None


def test_malformed_manifest_refuses(tmp_path):
    (tmp_path / baseline_reds.MANIFEST_NAME).write_text("[not json", encoding="utf-8")
    assert red_at_head(tmp_path, RUN, ID) is None


def test_backslash_ids_match_posix_manifest(tmp_path):
    _manifest(tmp_path, [ID])
    win = ID.replace("/", "\\")
    assert red_at_head(tmp_path, RUN, win) == f"pre-existing red: {ID}"


def test_backslash_manifest_matches_posix_blocker(tmp_path):
    _manifest(tmp_path, [ID.replace("/", "\\")])
    assert red_at_head(tmp_path, RUN, ID) == f"pre-existing red: {ID}"


def test_blocker_ids_extracts_trailing_punctuation_free():
    assert blocker_ids(f" {ID}. then {ID} ({OTHER}),") == [ID, OTHER]
